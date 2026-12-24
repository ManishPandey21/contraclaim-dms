from __future__ import annotations

from typing import Any

from ..services.session_service import INDEXES
from .runner import MigrationResult
from .v20261114_0001_skill_registry import apply_indexes, drop_indexes


VERSION = "20261225_0001"
NAME = "auth_sessions_indexes"
DESCRIPTION = "Index sign-in session records (per-user listing, and a TTL that purges ended sessions)."


async def upgrade(db: Any, dry_run: bool) -> MigrationResult:
    return MigrationResult(
        version=VERSION,
        name=NAME,
        status="dry_run" if dry_run else "applied",
        operations=await apply_indexes(db, INDEXES, dry_run),
    )


async def downgrade(db: Any, dry_run: bool) -> MigrationResult:
    return MigrationResult(
        version=VERSION,
        name=NAME,
        status="dry_run" if dry_run else "rolled_back",
        operations=await drop_indexes(db, INDEXES, dry_run),
    )
