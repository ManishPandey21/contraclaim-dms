"""Inventory and controlled requeue of held assignment alerts.

Read-only by default:

    python -m rbac_backend.scripts.assignment_alert_recovery inventory

Requeue (dry run unless --apply; at most 20 records per run):

    python -m rbac_backend.scripts.assignment_alert_recovery requeue \
        --kind drafter --id <record id> [--id ...] \
        --actor-email <a Super Admin's email> --reason "<why>" [--apply]

Only alerts held for the current recipient (exhausted, permanent_failure or
expired) are requeued, and only while the record still needs the alert and the
recipient is a valid, active user. Each requeue writes an audit event
(``assignment_alert.requeue``). Nothing here sends email: the scanner delivers
requeued alerts at its own pace (see services/assignment_alerts.py).

Output carries record ids, states and counts only: no email addresses or names.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from rbac_backend.core.database import disconnect, get_database
from rbac_backend.services.assignment_alerts import KINDS, REQUEUE_MAX_PER_RUN, inventory, requeue


async def _actor_id(db, email: str) -> str:
    user = await db.users.find_one({"email": email}, {"roles": 1, "is_active": 1})
    roles = {str(role).lower() for role in (user or {}).get("roles") or []}
    if not user or user.get("is_active") is False or "superadmin" not in roles:
        raise SystemExit("Refused: --actor-email must name an active Super Admin")
    return str(user["_id"])


async def _main_async(args: argparse.Namespace) -> int:
    db = await get_database()
    try:
        if args.command == "inventory":
            print(json.dumps(await inventory(db), indent=2, default=str))
            return 0
        actor_id = await _actor_id(db, args.actor_email)
        outcomes = await requeue(
            db,
            kind_name=args.kind,
            record_ids=args.id,
            actor_id=actor_id,
            reason=args.reason,
            apply=args.apply,
        )
        print(json.dumps({"applied": args.apply, "outcomes": outcomes}, indent=2, default=str))
        return 0
    finally:
        await disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("inventory", help="Read-only list of alerts still owed")
    rq = sub.add_parser("requeue", help="Return held alerts to the scanner")
    rq.add_argument("--kind", required=True, choices=sorted(KINDS))
    rq.add_argument("--id", required=True, action="append", help=f"Record id (repeat; at most {REQUEUE_MAX_PER_RUN})")
    rq.add_argument("--actor-email", required=True)
    rq.add_argument("--reason", required=True)
    rq.add_argument("--apply", action="store_true", help="Write the change (default is a dry run)")
    args = parser.parse_args()
    if args.command == "requeue" and len(args.id) > REQUEUE_MAX_PER_RUN:
        sys.exit(f"At most {REQUEUE_MAX_PER_RUN} records per run")
    raise SystemExit(asyncio.run(_main_async(args)))


if __name__ == "__main__":
    main()
