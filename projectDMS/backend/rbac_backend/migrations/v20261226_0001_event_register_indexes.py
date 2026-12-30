from __future__ import annotations

from typing import Any

from ..services.event_register.store import INDEXES
from .runner import MigrationResult
from .v20261114_0001_skill_registry import apply_indexes, drop_indexes

VERSION = "20261226_0001"
NAME = "event_register_indexes"
DESCRIPTION = (
    "Index the Master Contractual Event Register (assertions, developments, events, issues, contractual "
    "provisions and their occurrences, potential claims, revisions, runs, snapshots). New collections only."
)


async def upgrade(db: Any, dry_run: bool) -> MigrationResult:
    return MigrationResult(
        version=VERSION,
        name=NAME,
        status="dry_run" if dry_run else "applied",
        operations=await apply_indexes(db, INDEXES, dry_run),
        notices=[
            "Creates indexes on collections that no earlier release writes; no existing record is read or changed.",
            "Rollback drops these indexes only and never drops a collection or a record.",
        ],
    )


async def downgrade(db: Any, dry_run: bool) -> MigrationResult:
    return MigrationResult(
        version=VERSION,
        name=NAME,
        status="dry_run" if dry_run else "rolled_back",
        operations=await drop_indexes(db, INDEXES, dry_run),
    )
