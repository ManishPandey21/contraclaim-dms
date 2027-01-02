"""Operator action: classify the events of letters the register has already read, from their stored metadata.

    python -m rbac_backend.scripts.event_register_classify --organization <id> --project <id> [--write]

Run inside the backend container. Without ``--write`` it only reports what
would change. It reads no letter again, sends nothing to a model and records
no statement: it carries each letter's extracted metadata (asset type,
location, work type, issue nature, claim category and the rest) to the events
that letter's statements already sit on, as unreviewed suggestions. It is
refused for a project that is not on the pilot list (``EVENT_REGISTER_SCOPES``)
and while ``EVENT_REGISTER_CLASSIFICATION`` is off. Nothing is deleted.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import List, Optional


async def _main(args: argparse.Namespace) -> int:
    from ..core.config import settings
    from ..core.database import connect, disconnect, get_database
    from ..services.event_register import classification
    from ..services.event_register.store import RegisterStore

    await connect()
    try:
        store = RegisterStore(await get_database())
        key = RegisterStore.key(args.organization, args.project)
        result = await classification.classify_project(store, key, dry_run=not args.write, settings=settings)
        sys.stdout.write(json.dumps({"written": bool(args.write), **result}, default=str, indent=2) + "\n")
        return 2 if result.get("skipped_not_switched_on") else 0
    finally:
        await disconnect()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--organization", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--write", action="store_true", help="record the classification; without it nothing changes")
    return parser


def main(argv: Optional[List[str]] = None) -> None:
    raise SystemExit(asyncio.run(_main(_parser().parse_args(argv))))


if __name__ == "__main__":
    main()
