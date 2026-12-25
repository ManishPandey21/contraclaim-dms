"""Removing the retired ``password`` field from user records, on a real MongoDB."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

from rbac_backend.core.security import get_password_hash, verify_password
from rbac_backend.scripts.remove_legacy_password_field import run

MONGODB_URI_ENV = "USER_RECORDS_MONGODB_URI"
pytestmark = pytest.mark.integration

LEFTOVER = "leftover-123"  # 12 characters, like the records this is for


@asynccontextmanager
async def _users() -> AsyncIterator:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"{MONGODB_URI_ENV} is not set")
    client = AsyncIOMotorClient(uri)
    name = f"password_field_{uuid.uuid4().hex[:12]}"
    db = client[name]
    try:
        await db.users.insert_many(
            [
                {"_id": "clean", "email": "clean@example.com", "hashed_password": get_password_hash("Clean-Passw0rd")},
                {
                    "_id": "carrier",
                    "email": "carrier@example.com",
                    "hashed_password": get_password_hash("Carrier-Passw0rd"),
                    "password": LEFTOVER,
                    "credential_version": 3,
                },
                {
                    "_id": "off",
                    "email": "off@example.com",
                    "hashed_password": get_password_hash("Off-Passw0rd"),
                    "password": LEFTOVER,
                    "disabled": True,
                },
                {"_id": "no-hash", "email": "nohash@example.com", "password": LEFTOVER},
            ]
        )
        yield db
    finally:
        await client.drop_database(name)
        client.close()


async def test_the_report_changes_nothing_and_never_shows_a_value() -> None:
    async with _users() as db:
        before = [document async for document in db.users.find({}).sort("_id", 1)]

        report = await run(db)

        assert [document async for document in db.users.find({}).sort("_id", 1)] == before
        assert report["mode"] == "dry-run" and report["removed"] == [] and report["remaining"] == 3
        assert sorted(entry["user_id"] for entry in report["carrying_field"]) == ["carrier", "no-hash", "off"]
        assert {"user_id": "off", "enabled": False, "has_usable_hash": True} in report["carrying_field"]
        assert report["skipped"] == [{"user_id": "no-hash", "reason": "no usable hashed_password"}]
        text = json.dumps(report)
        assert LEFTOVER not in text and "$2b$" not in text and "@example.com" not in text


async def test_applying_removes_only_the_field_and_sign_in_is_unchanged() -> None:
    async with _users() as db:
        before = await db.users.find_one({"_id": "carrier"})

        report = await run(db, apply=True)

        assert sorted(report["removed"]) == ["carrier", "off"]
        after = await db.users.find_one({"_id": "carrier"})
        assert "password" not in after
        assert after == {key: value for key, value in before.items() if key != "password"}
        assert verify_password("Carrier-Passw0rd", after["hashed_password"])
        assert after["credential_version"] == 3  # nobody is signed out by this
        # An account with nothing to sign in with is left for a person to look at.
        assert (await db.users.find_one({"_id": "no-hash"}))["password"] == LEFTOVER
        assert report["remaining"] == 1
        # Running it again finds nothing more to do.
        assert (await run(db, apply=True))["removed"] == []


async def test_the_field_can_be_removed_from_accounts_without_a_hash_when_asked() -> None:
    async with _users() as db:
        report = await run(db, apply=True, include_without_hash=True)
        assert sorted(report["removed"]) == ["carrier", "no-hash", "off"]
        assert report["remaining"] == 0 and report["skipped"] == []


async def test_a_record_whose_password_was_written_meanwhile_is_not_touched(monkeypatch) -> None:
    from rbac_backend.scripts import remove_legacy_password_field as module

    async with _users() as db:
        found = module.find_records

        async def _then_the_password_changes(database):
            records = await found(database)
            await database.users.update_one(
                {"_id": "carrier"}, {"$set": {"hashed_password": get_password_hash("Brand-New-Passw0rd")}}
            )
            return records

        monkeypatch.setattr(module, "find_records", _then_the_password_changes)
        report = await run(db, apply=True)

        assert report["removed"] == ["off"]
        assert {"user_id": "carrier", "reason": "changed since it was read"} in report["skipped"]
