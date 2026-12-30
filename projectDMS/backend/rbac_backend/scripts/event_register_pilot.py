"""Operator action: a bounded first run of the event register over one project's existing letters.

    python -m rbac_backend.scripts.event_register_pilot survey   --organization <id> --project <id>
    python -m rbac_backend.scripts.event_register_pilot queue    --organization <id> --project <id> \\
        --batch <name> (--limit <n> | --documents <id,id,...>) --actor <user id> --reason "<why>" [--write]
    python -m rbac_backend.scripts.event_register_pilot status   --organization <id> --project <id> [--batch <name>]
    python -m rbac_backend.scripts.event_register_pilot withdraw --organization <id> --project <id> \\
        --batch <name> --actor <user id> --reason "<why>" [--include-reviewed] [--confirm]
    python -m rbac_backend.scripts.event_register_pilot restore  --organization <id> --project <id> \\
        --batch <name> --actor <user id> --reason "<why>"

Run inside the backend container. ``queue`` queues DRY runs unless ``--write`` is
given, and ``withdraw`` only reports unless ``--confirm`` is given. The command
switches nothing on and starts no worker: a project that is not on the pilot
list (``EVENT_REGISTER_SCOPES``) is refused, and queued runs wait until a worker
is started (``START_EVENT_REGISTER_WORKERS``). Nothing is ever deleted.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any, List, Optional


async def _main(args: argparse.Namespace) -> int:
    from ..core.config import settings
    from ..core.database import connect, disconnect, get_database
    from ..services.audit_event_service import AuditEventService
    from ..services.event_register.pilot import PilotRuns
    from ..services.event_register.store import RegisterError, RegisterStore

    await connect()
    try:
        db = await get_database()
        pilot = PilotRuns(db, settings=settings, audit=AuditEventService(db))
        key = RegisterStore.key(args.organization, args.project)
        try:
            result: Any
            if args.step == "survey":
                result = await pilot.survey(key)
            elif args.step == "queue":
                result = await pilot.queue(key, batch=args.batch, actor_id=args.actor, reason=args.reason,
                                           limit=args.limit,
                                           document_ids=args.documents.split(",") if args.documents else None,
                                           dry_run=not args.write)
            elif args.step == "status":
                result = await pilot.status(key, batch=args.batch)
            elif args.step == "withdraw":
                result = await pilot.withdraw(key, batch=args.batch, actor_id=args.actor, reason=args.reason,
                                              include_reviewed=args.include_reviewed, confirm=args.confirm)
            else:
                result = await pilot.restore(key, batch=args.batch, actor_id=args.actor, reason=args.reason)
        except RegisterError as exc:
            sys.stderr.write(f"refused: {exc}\n")
            return 2
        sys.stdout.write(json.dumps(result, default=str, indent=2) + "\n")
        return 0
    finally:
        await disconnect()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    steps = parser.add_subparsers(dest="step", required=True)
    for name in ("survey", "queue", "status", "withdraw", "restore"):
        step = steps.add_parser(name)
        step.add_argument("--organization", required=True)
        step.add_argument("--project", required=True)
        if name == "status":
            step.add_argument("--batch")
        if name in {"queue", "withdraw", "restore"}:
            step.add_argument("--batch", required=True)
            step.add_argument("--actor", required=True, help="the user id of the person running the step")
            step.add_argument("--reason", required=True)
        if name == "queue":
            which = step.add_mutually_exclusive_group(required=True)
            which.add_argument("--limit", type=int, help="this many of the ready letters, oldest first")
            which.add_argument("--documents", help="the document ids to process, separated by commas")
            step.add_argument("--write", action="store_true", help="queue real runs; without it the runs are dry")
        if name == "withdraw":
            step.add_argument("--include-reviewed", action="store_true")
            step.add_argument("--confirm", action="store_true")
    return parser


def main(argv: Optional[List[str]] = None) -> None:
    raise SystemExit(asyncio.run(_main(_parser().parse_args(argv))))


if __name__ == "__main__":
    main()
