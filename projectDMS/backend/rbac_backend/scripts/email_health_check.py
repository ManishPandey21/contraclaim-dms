"""Exit non-zero when outbound email is failing, from state every process shares.

Production has no metrics scraper, and the /metrics counters are per process
(the contract worker, which sends the daily key-date reminders, serves no
/metrics at all). This check reads MongoDB instead, so it sees every sender:

* notification delivery logs over the window: any failure and no success;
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


async def check(db, *, window_hours: float, max_pending_age_hours: float) -> dict:
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=window_hours)).replace(tzinfo=None)
    problems, attention = [], []

    logs = db.notification_delivery_logs
    by_result: dict = {}
    async for row in logs.aggregate([
        {"$match": {"channel": "email", "created_at": {"$gte": since}}},
        {"$group": {"_id": {"status": "$status", "error_code": "$error_code"}, "n": {"$sum": 1}}},
    ]):
        key = row["_id"].get("error_code") or row["_id"].get("status") or "unknown"
        by_result[key] = by_result.get(key, 0) + row["n"]
    sent = by_result.get("sent", 0)
    failed = sum(n for k, n in by_result.items() if k != "sent")
    # A rejected credential is never transient: report it even when some mail
    # still went out (another source, or the credential flapping).
    auth_failures = by_result.get("authentication_failure", 0)
    if auth_failures:
        problems.append(f"{auth_failures} SMTP authentication failure(s) in {window_hours:g} h")
    if sent and failed / (sent + failed) > MAX_FAILURE_RATE:
        attention.append(f"{failed} of {sent + failed} notification emails failed in {window_hours:g} h")
    if failed and not sent:
        problems.append(f"{failed} notification emails failed and none was delivered in {window_hours:g} h")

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
        "open_smtp_circuits": open_circuits,
        "assignment_alerts": alerts,
        "problems": problems,
        "attention": attention,
        "status": "failing" if problems else ("attention" if attention else "ok"),
    }


async def _main(args) -> int:
    db = await get_database()
    try:
        report = await check(db, window_hours=args.window_hours, max_pending_age_hours=args.max_pending_age_hours)
    finally:
        await disconnect()
    print(json.dumps(report, indent=2))
    return {"ok": 0, "failing": 1, "attention": 2}[report["status"]]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--window-hours", type=float, default=24.0)
    parser.add_argument("--max-pending-age-hours", type=float, default=2.0)
    raise SystemExit(asyncio.run(_main(parser.parse_args())))


if __name__ == "__main__":
    main()
