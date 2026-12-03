"""Exit non-zero when outbound email is failing, from state every process shares.

Production has no metrics scraper, and the /metrics counters are per process
(the contract worker, which sends the daily key-date reminders, serves no
/metrics at all). This check reads MongoDB instead, so it sees every sender:

* notification delivery logs over the window: failures and no success, an
  unsent authentication failure, an expired email, or a deferred email long
  past its retry time (failing); any undelivered email, as in a partially
  delivered scheduled run, or one deferred for retry (attention);
* notification email retry state (F1 fix, #136): a pending/deferred row whose
  lease expired long ago (the retry pass is not running), emails that
  exhausted their retries, and sends whose delivery could not be confirmed
  (possible duplicates); a marked email with no retry index (every recovery
  scan is a collection scan); a backlog owed longer than the age limit; and
  the emails deferred because the SMTP circuit was open;
* an open SMTP circuit (``smtp_circuit_breakers``);
* assignment alerts owed for longer than the age limit, or held for a decision;
* assignment-alert leases that expired and were never reclaimed (a scanner
  that died mid-delivery and has not run since).

Run it inside the backend container from cron or an uptime monitor:

    docker compose ... exec -T backend python -m rbac_backend.scripts.email_health_check

Exit 0 healthy, 1 failing, 2 needs attention (held alerts). Output is counts
and states only: no addresses, names or credential material.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timedelta, timezone

from rbac_backend.core.database import disconnect, get_database
from rbac_backend.services.assignment_alerts import KINDS, LEASE_DURATION, TERMINAL_STATES, _as_aware


MAX_PENDING_ALERTS = 50
MAX_FAILURE_RATE = 0.2
# The index the retry pass finds due rows through (utils/notification_service.py).
RETRY_INDEX_KEYS = ["retry_schema", "channel", "status", "next_retry_at"]


async def check(db, *, window_hours: float, max_pending_age_hours: float, max_backlog_age_hours: float = 4.0) -> dict:
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=window_hours)).replace(tzinfo=None)
    problems, attention = [], []

    logs = db.notification_delivery_logs
    by_result: dict = {}
    by_status: dict = {}
    unsent_auth = 0
    async for row in logs.aggregate([
        {"$match": {"channel": "email", "created_at": {"$gte": since}}},
        {"$group": {"_id": {"status": "$status", "error_code": "$error_code"}, "n": {"$sum": 1}}},
    ]):
        status = row["_id"].get("status") or "unknown"
        key = row["_id"].get("error_code") or status
        by_result[key] = by_result.get(key, 0) + row["n"]
        by_status[status] = by_status.get(status, 0) + row["n"]
        if row["_id"].get("error_code") == "authentication_failure" and status != "sent":
            unsent_auth += row["n"]
    sent = by_status.get("sent", 0)
    # Skipped rows (opted out, no address) are not delivery failures. Deferred
    # rows wait for the retry pass (F1 fix) and are reported on their own.
    failed = by_status.get("failed", 0) + by_status.get("expired", 0)
    deferred = by_status.get("deferred", 0)
    # A rejected credential is never transient: report it even when some mail
    # still went out (another source, or the credential flapping).
    if unsent_auth:
        problems.append(f"{unsent_auth} SMTP authentication failure(s) in {window_hours:g} h")
    if failed and not sent:
        problems.append(f"{failed} notification emails failed and none was delivered in {window_hours:g} h")
    elif failed:
        message = f"{failed} of {sent + failed} notification emails were not delivered in {window_hours:g} h"
        if failed / (sent + failed) > MAX_FAILURE_RATE:
            problems.append(message)
        else:
            # Below the failure-rate limit this is still a partial run that lost
            # reminders (2026-12-02 08:15 UTC: 112 of 124 sent), so ask for a look.
            attention.append(message)
    if by_status.get("expired"):
        problems.append(f"{by_status['expired']} notification email(s) expired before they could be sent")
    # The retry pass runs every 30 s; a deferred row long past its retry time
    # means it is not running.
    overdue = await logs.count_documents({
        "channel": "email", "status": "deferred",
        "next_retry_at": {"$lt": (now - 2 * LEASE_DURATION).replace(tzinfo=None)}})
    if overdue:
        problems.append(f"{overdue} deferred notification email(s) overdue for retry")
    elif deferred:
        attention.append(f"{deferred} notification email(s) deferred, waiting for retry")
    # A lease lasts one delivery; one that expired long ago on a row still owed
    # means its sender died and no retry pass has reclaimed it.
    stale_email_leases = await logs.count_documents({
        "channel": "email", "status": {"$in": ["pending", "deferred"]},
        "lease_until": {"$lt": (now - 2 * LEASE_DURATION).replace(tzinfo=None)}})
    if stale_email_leases:
        problems.append(f"{stale_email_leases} notification email lease(s) expired and not reclaimed")
    exhausted = await logs.count_documents({
        "channel": "email", "status": "failed", "updated_at": {"$gte": since},
        "$or": [{"error_code": "delivery_uncertain"}, {"error_message": {"$regex": "^Gave up after"}}]})
    if exhausted:
        problems.append(f"{exhausted} notification email(s) exhausted their retries in {window_hours:g} h")
    uncertain = await logs.count_documents({
        "channel": "email", "created_at": {"$gte": since}, "uncertain_count": {"$gte": 1}})
    if uncertain:
        attention.append(f"{uncertain} notification email(s) with unconfirmed delivery (possible duplicate)")

    # The retry index is created on first use, so it is absent until the first
    # marked email; once one exists, a missing index means a collection scan
    # every 30 s.
    marked = await logs.count_documents({"channel": "email", "retry_schema": 1}, limit=1)
    index_keys = [list((ix.get("key") or {}).keys()) async for ix in logs.list_indexes()]
    retry_index_present = RETRY_INDEX_KEYS in index_keys
    if marked and not retry_index_present:
        problems.append("notification email retry index is missing")
    backlog_filter = {"channel": "email", "retry_schema": 1, "status": {"$in": ["pending", "deferred"]}}
    backlog = await logs.count_documents(backlog_filter)
    oldest_owed = await logs.find_one(backlog_filter, {"created_at": 1}, sort=[("created_at", 1)])
    owed_since = _as_aware((oldest_owed or {}).get("created_at"))
    backlog_age_h = round((now - owed_since).total_seconds() / 3600, 1) if owed_since else 0.0
    if backlog_age_h > max_backlog_age_hours:
        problems.append(f"{backlog} notification email(s) still owed, the oldest owed for {backlog_age_h} h")
    circuit_deferrals = by_result.get("circuit_open", 0)

    open_circuits = await db.smtp_circuit_breakers.count_documents({"open_until": {"$gt": now.replace(tzinfo=None)}})
    if open_circuits:
        problems.append(f"{open_circuits} SMTP circuit(s) open")

    alerts: dict = {}
    for kind in KINDS.values():
        coll = db[kind.collection]
        needed = kind.needs_alert_filter(now)
        held = await coll.count_documents({"$and": [needed, {kind.f("state"): {"$in": list(TERMINAL_STATES)}}]})
        oldest = await coll.find_one(
            {"$and": [needed, {kind.f("state"): {"$nin": list(TERMINAL_STATES)}}, {kind.f("first_seen_at"): {"$ne": None}}]},
            {kind.f("first_seen_at"): 1},
            sort=[(kind.f("first_seen_at"), 1)],
        )
        first = _as_aware((oldest or {}).get(kind.f("first_seen_at")))
        age_h = round((now - first).total_seconds() / 3600, 1) if first else 0.0
        # A lease is held only for one delivery (at most LEASE_DURATION). One
        # that expired long ago and was never released or re-claimed means the
        # scanner died mid-delivery and has not run since.
        stale = await coll.count_documents(
            {kind.f("lease_until"): {"$lt": (now - 2 * LEASE_DURATION).replace(tzinfo=None)}})
        pending = await coll.count_documents({"$and": [needed, {kind.f("state"): {"$nin": list(TERMINAL_STATES)}}]})
        alerts[kind.name] = {"held": held, "pending": pending, "oldest_pending_hours": age_h, "stale_leases": stale}
        if pending > MAX_PENDING_ALERTS:
            attention.append(f"{pending} {kind.name} alerts pending (limit {MAX_PENDING_ALERTS})")
        if stale:
            problems.append(f"{stale} {kind.name} alert lease(s) expired and not reclaimed")
        if age_h > max_pending_age_hours:
            problems.append(f"{kind.name} alert owed for {age_h} h")
        if held:
            attention.append(f"{held} {kind.name} alert(s) held for an operator decision")

    return {
        "checked_at": now.isoformat(),
        "window_hours": window_hours,
        "notification_emails": by_result,
        "notification_email_status": by_status,
        "notification_email_retry": {
            "stale_leases": stale_email_leases, "exhausted": exhausted, "uncertain": uncertain,
            "retry_index_present": retry_index_present, "backlog": backlog,
            "oldest_backlog_hours": backlog_age_h, "circuit_open_deferrals": circuit_deferrals},
        "open_smtp_circuits": open_circuits,
        "assignment_alerts": alerts,
        "problems": problems,
        "attention": attention,
        "status": "failing" if problems else ("attention" if attention else "ok"),
    }


async def _main(args) -> int:
    db = await get_database()
    try:
        report = await check(db, window_hours=args.window_hours, max_pending_age_hours=args.max_pending_age_hours,
                             max_backlog_age_hours=args.max_backlog_age_hours)
    finally:
        await disconnect()
    print(json.dumps(report, indent=2))
    return {"ok": 0, "failing": 1, "attention": 2}[report["status"]]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--window-hours", type=float, default=24.0)
    parser.add_argument("--max-pending-age-hours", type=float, default=2.0)
    parser.add_argument("--max-backlog-age-hours", type=float, default=4.0)
    raise SystemExit(asyncio.run(_main(parser.parse_args())))


if __name__ == "__main__":
    main()
