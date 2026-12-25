"""Remove the retired ``password`` field from user records.

Sign-in verifies ``hashed_password`` (``services/credential_fields.py``). A
``password`` field on a user record is read by nothing; it is left over from
before that, every credential write removes it, and an account whose password
has not been written since still carries it. This removes it from the rest.

It reports first and changes nothing unless ``--apply`` is given. The value of
the field is never read out of the database: records are selected by the
field's existence and fetched without it. Only the field is removed; the
sign-in credential, the credential generation and every session stay as they
are. An account that has no usable ``hashed_password`` is reported and left
alone unless ``--include-without-hash`` is given.

Run it inside the backend container (the host interpreter has none of the
app's dependencies)::

    docker compose -f docker-compose.prod.yml -f docker-compose.mongo-replicaset.yml \\
        exec -T backend python -m rbac_backend.scripts.remove_legacy_password_field

Running it with ``--apply`` against production is a production write and
needs its own authorization.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from typing import Any, Dict, List

if __package__ in {None, ""}:  # pragma: no cover - direct script execution
    sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from rbac_backend.services.credential_fields import (
    PASSWORD_HASH_FIELD,
    PLAINTEXT_PASSWORD_FIELD,
)

_BCRYPT = re.compile(r"^\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}$")
_CARRIES_FIELD = {PLAINTEXT_PASSWORD_FIELD: {"$exists": True}}


def _usable(value: Any) -> bool:
    return isinstance(value, str) and bool(_BCRYPT.match(value))


async def find_records(db: Any) -> List[Dict[str, Any]]:
    """Accounts that carry the field: id, whether enabled, whether sign-in has a usable hash."""
    cursor = db.users.find(_CARRIES_FIELD, {PASSWORD_HASH_FIELD: 1, "disabled": 1})
    return [
        {
            "user_id": str(document["_id"]),
            "enabled": not document.get("disabled", False),
            "has_usable_hash": _usable(document.get(PASSWORD_HASH_FIELD)),
            "_id": document["_id"],
            "_hash": document.get(PASSWORD_HASH_FIELD),
        }
        async for document in cursor
    ]


async def run(db: Any, *, apply: bool = False, include_without_hash: bool = False) -> Dict[str, Any]:
    records = await find_records(db)
    removed: List[str] = []
    skipped: List[Dict[str, str]] = []
    for record in records:
        if not record["has_usable_hash"] and not include_without_hash:
            skipped.append({"user_id": record["user_id"], "reason": "no usable hashed_password"})
            continue
        if not apply:
            continue
        # Only while the record is still as it was read: a password written in
        # between has already removed the field and must not be touched again.
        result = await db.users.update_one(
            {"_id": record["_id"], PASSWORD_HASH_FIELD: record["_hash"], **_CARRIES_FIELD},
            {"$unset": {PLAINTEXT_PASSWORD_FIELD: ""}},
        )
        if result.modified_count == 1:
            removed.append(record["user_id"])
        else:
            skipped.append({"user_id": record["user_id"], "reason": "changed since it was read"})
    return {
        "mode": "apply" if apply else "dry-run",
        "carrying_field": [
            {key: record[key] for key in ("user_id", "enabled", "has_usable_hash")} for record in records
        ],
        "removed": removed,
        "skipped": skipped,
        "remaining": await db.users.count_documents(_CARRIES_FIELD),
    }


async def _main_async(args: argparse.Namespace) -> int:
    from rbac_backend.core.database import disconnect, get_database

    try:
        report = await run(
            await get_database(), apply=args.apply, include_without_hash=args.include_without_hash
        )
    finally:
        await disconnect()
    print(json.dumps(report, indent=2))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Report or remove the retired password field on user records.")
    parser.add_argument("--apply", action="store_true", help="remove the field (default: report only)")
    parser.add_argument(
        "--include-without-hash",
        action="store_true",
        help="also remove it from accounts that have no usable hashed_password",
    )
    raise SystemExit(asyncio.run(_main_async(parser.parse_args())))


if __name__ == "__main__":
    main()
