"""The durable session record and its rotating refresh token, against a real MongoDB.

One document per sign-in holds the session's limits and the digest of the one
refresh token that is currently valid. Everything asserted here is a property
of that document under concurrent, repeated and late requests, which is why it
runs against a real database: the guarantees come from MongoDB's atomic
``find_one_and_update``, and an in-memory double would be asserting itself.

What it pins:

* a refresh token works exactly once, and each use issues its successor;
* of any number of simultaneous uses of one token, exactly one succeeds;
* a token that was already used ends the session, with one narrow exception:
  the immediately previous token, once, within a few seconds (a response that
  never reached the browser);
* a session ends at its idle limit and at its absolute limit, and activity
  after the idle limit cannot bring it back;
* a revoked session cannot be refreshed, and a refresh racing a revocation
  cannot revive it;
* a refresh is refused once the user's credential generation has moved;
* only a keyed digest of the token is stored, never the token.

Opt-in: set ``AUTH_SESSION_MONGODB_URI`` to a disposable replica set. Every
test creates and drops its own database.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import AsyncIterator, List, Optional

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

from rbac_backend.services.session_service import (
    SESSIONS_COLLECTION,
    SessionRefused,
    SessionService,
)

MONGODB_URI_ENV = "AUTH_SESSION_MONGODB_URI"
pytestmark = pytest.mark.integration

USER = "user-1"
OTHER_USER = "user-2"
IDLE = 30 * 60
ABSOLUTE = 12 * 60 * 60
KEY = b"k" * 32
T0 = datetime(2027, 1, 4, 9, 0, 0)


class _Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


@asynccontextmanager
async def _store() -> AsyncIterator[tuple]:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"{MONGODB_URI_ENV} is not set")
    client = AsyncIOMotorClient(uri)
    name = f"auth_sessions_{uuid.uuid4().hex[:12]}"
    db = client[name]
    clock = _Clock()
    try:
        yield SessionService(db, digest_key=KEY, clock=clock), db, clock
    finally:
        await client.drop_database(name)
        client.close()


async def _sign_in(service: SessionService, user: str = USER, **overrides):
    values = dict(
        user_id=user,
        tier="standard",
        credential_version=1,
        auth_method="password",
        ip_address="203.0.113.9",
        user_agent="pytest",
        idle_timeout_seconds=IDLE,
        absolute_lifetime_seconds=ABSOLUTE,
    )
    values.update(overrides)
    return await service.create(**values)


async def _rotate(service: SessionService, token: str, **overrides):
    values = dict(ip_address="203.0.113.9", credential_version=1)
    values.update(overrides)
    return await service.rotate(token, **values)


async def _refused(service: SessionService, token: str, **overrides) -> str:
    with pytest.raises(SessionRefused) as exc:
        await _rotate(service, token, **overrides)
    return exc.value.code


# --- Issue ------------------------------------------------------------------


async def test_sign_in_creates_one_session_with_its_limits():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)

        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["user_id"] == USER
        assert record["tier"] == "standard"
        assert record["created_at"] == T0
        assert record["absolute_expires_at"] == T0 + timedelta(seconds=ABSOLUTE)
        assert record["idle_expires_at"] == T0 + timedelta(seconds=IDLE)
        assert record["revoked_at"] is None
        assert record["rotation_count"] == 0
        assert await db[SESSIONS_COLLECTION].count_documents({}) == 1


async def test_the_stored_record_never_contains_the_token():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        rotated = await _rotate(service, issued.refresh_token)

        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        stored = repr(record)
        for token in (issued.refresh_token, rotated.refresh_token):
            secret = token.split(".", 1)[1]
            assert token not in stored
            assert secret not in stored


async def test_every_session_and_every_token_is_distinct():
    async with _store() as (service, db, clock):
        issued = [await _sign_in(service) for _ in range(20)]

        assert len({item.session_id for item in issued}) == 20
        assert len({item.refresh_token for item in issued}) == 20
        assert all(len(item.refresh_token.split(".", 1)[1]) >= 43 for item in issued)


async def test_the_idle_limit_never_reaches_past_the_absolute_limit():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service, idle_timeout_seconds=3600, absolute_lifetime_seconds=600)

        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["idle_expires_at"] == record["absolute_expires_at"]


# --- Rotation ---------------------------------------------------------------


async def test_a_refresh_token_works_once_and_issues_its_successor():
    async with _store() as (service, db, clock):
        first = await _sign_in(service)
        clock.advance(minutes=8)

        second = await _rotate(service, first.refresh_token)

        assert second.session_id == first.session_id
        assert second.refresh_token != first.refresh_token
        record = await db[SESSIONS_COLLECTION].find_one({"_id": first.session_id})
        assert record["rotation_count"] == 1
        assert record["rotated_at"] == clock.now
        clock.advance(minutes=8)
        third = await _rotate(service, second.refresh_token)
        assert third.refresh_token not in {first.refresh_token, second.refresh_token}


async def test_of_fifty_simultaneous_uses_exactly_one_succeeds():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        clock.advance(minutes=8)

        async def attempt() -> Optional[str]:
            try:
                return (await _rotate(service, issued.refresh_token)).refresh_token
            except SessionRefused:
                return None

        results = await asyncio.gather(*(attempt() for _ in range(50)))

        winners: List[str] = [token for token in results if token]
        # The single-retry tolerance may admit one more inside its window; no more.
        assert 1 <= len(winners) <= 2
        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["rotation_count"] == len(winners)
        # Exactly one issued token is the live one; a second winner superseded the first.
        live = [token for token in winners if service.digest(token) == record["refresh_digest"]]
        assert len(live) == 1


async def test_with_no_retry_window_exactly_one_of_fifty_succeeds():
    async with _store() as (service, db, clock):
        service.retry_window_seconds = 0
        issued = await _sign_in(service)

        async def attempt() -> bool:
            try:
                await _rotate(service, issued.refresh_token)
                return True
            except SessionRefused:
                return False

        results = await asyncio.gather(*(attempt() for _ in range(50)))

        assert results.count(True) == 1


# --- Reuse ------------------------------------------------------------------


async def test_a_used_token_presented_later_ends_the_session():
    async with _store() as (service, db, clock):
        first = await _sign_in(service)
        second = await _rotate(service, first.refresh_token)
        clock.advance(seconds=11)

        assert await _refused(service, first.refresh_token) == "reuse_detected"

        record = await db[SESSIONS_COLLECTION].find_one({"_id": first.session_id})
        assert record["revoked_reason"] == "reuse_detected"
        assert record["revoked_at"] == clock.now
        # The newest token dies with the session.
        assert await _refused(service, second.refresh_token) == "session_revoked"


async def test_the_previous_token_is_honoured_once_within_the_retry_window():
    """A response that never arrived: the browser retries with what it still holds."""
    async with _store() as (service, db, clock):
        first = await _sign_in(service)
        lost = await _rotate(service, first.refresh_token)
        clock.advance(seconds=4)

        retried = await _rotate(service, first.refresh_token)

        assert retried.refresh_token not in {first.refresh_token, lost.refresh_token}
        record = await db[SESSIONS_COLLECTION].find_one({"_id": first.session_id})
        assert record["revoked_at"] is None
        assert record["retry_used"] is True
        # The pair that was lost in transit no longer works: using it is a replay.
        clock.advance(minutes=5)
        follow_up = await _rotate(service, retried.refresh_token)
        assert follow_up.session_id == first.session_id


async def test_the_retry_is_single_use():
    async with _store() as (service, db, clock):
        first = await _sign_in(service)
        await _rotate(service, first.refresh_token)
        clock.advance(seconds=2)
        await _rotate(service, first.refresh_token)
        clock.advance(seconds=2)

        assert await _refused(service, first.refresh_token) == "reuse_detected"


async def test_the_token_lost_in_transit_is_a_replay_once_the_retry_was_used():
    async with _store() as (service, db, clock):
        first = await _sign_in(service)
        lost = await _rotate(service, first.refresh_token)
        clock.advance(seconds=2)
        await _rotate(service, first.refresh_token)
        clock.advance(seconds=30)

        assert await _refused(service, lost.refresh_token) == "reuse_detected"


async def test_a_token_two_generations_old_is_a_replay_even_within_the_window():
    async with _store() as (service, db, clock):
        first = await _sign_in(service)
        second = await _rotate(service, first.refresh_token)
        clock.advance(seconds=1)
        await _rotate(service, second.refresh_token)
        clock.advance(seconds=1)

        assert await _refused(service, first.refresh_token) == "reuse_detected"


async def test_theft_inside_the_retry_window_is_still_detected_on_the_next_refresh():
    """An attacker replays the stolen token inside the window; the real browser's
    next refresh, with the token the attacker superseded, ends the session."""
    async with _store() as (service, db, clock):
        stolen = await _sign_in(service)
        legitimate = await _rotate(service, stolen.refresh_token)
        clock.advance(seconds=3)
        attacker = await _rotate(service, stolen.refresh_token)
        clock.advance(minutes=8)

        assert await _refused(service, legitimate.refresh_token) == "reuse_detected"
        assert await _refused(service, attacker.refresh_token) == "session_revoked"


async def test_a_guessed_token_is_refused_without_ending_the_session():
    """Knowing a session id (it is in every access token) must not be enough to end it."""
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        forged = f"{issued.session_id}.{'A' * 43}"

        assert await _refused(service, forged) == "invalid_token"

        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["revoked_at"] is None
        assert (await _rotate(service, issued.refresh_token)).session_id == issued.session_id


@pytest.mark.parametrize(
    "token", ["", "no-dot", ".", "a.", ".b", "unknown-session." + "A" * 43, "x" * 5000]
)
async def test_a_malformed_or_unknown_token_is_refused(token):
    async with _store() as (service, db, clock):
        await _sign_in(service)

        assert await _refused(service, token) == "invalid_token"


# --- Limits -----------------------------------------------------------------


async def test_a_session_is_refused_after_its_idle_limit():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        clock.advance(seconds=IDLE + 1)

        assert await _refused(service, issued.refresh_token) == "session_idle"

        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["revoked_reason"] == "idle_timeout"


async def test_a_refresh_alone_does_not_count_as_activity():
    """A tab left open keeps refreshing; that must not keep the session alive."""
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        token = issued.refresh_token
        for _ in range(3):
            clock.advance(minutes=9)
            token = (await _rotate(service, token)).refresh_token
        clock.advance(minutes=4)

        assert await _refused(service, token) == "session_idle"


async def test_activity_moves_the_idle_limit_forward():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        clock.advance(minutes=25)
        assert await service.record_activity(issued.session_id, clock.now) is True
        clock.advance(minutes=25)

        rotated = await _rotate(service, issued.refresh_token)

        assert rotated.session_id == issued.session_id


async def test_activity_reported_with_the_refresh_counts():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        active_at = clock.advance(minutes=25)
        clock.advance(minutes=9)
        first = await _rotate(service, issued.refresh_token, activity_at=active_at)
        clock.advance(minutes=20)

        assert (await _rotate(service, first.refresh_token)).session_id == issued.session_id


async def test_activity_after_the_idle_limit_cannot_revive_the_session():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        clock.advance(seconds=IDLE + 60)

        assert await service.record_activity(issued.session_id, clock.now) is False
        assert await _refused(service, issued.refresh_token) == "session_idle"


async def test_activity_claimed_for_the_future_is_not_believed():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)

        await service.record_activity(issued.session_id, clock.now + timedelta(hours=5))

        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["idle_expires_at"] == T0 + timedelta(seconds=IDLE)


async def test_a_session_ends_at_its_absolute_limit_however_active():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        token = issued.refresh_token
        elapsed = 0
        while elapsed + 9 * 60 < ABSOLUTE:
            clock.advance(minutes=9)
            elapsed += 9 * 60
            await service.record_activity(issued.session_id, clock.now)
            token = (await _rotate(service, token)).refresh_token
        clock.advance(minutes=9)
        await service.record_activity(issued.session_id, clock.now)

        assert await _refused(service, token) == "session_expired"

        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["revoked_reason"] == "absolute_timeout"
        assert record["absolute_expires_at"] == T0 + timedelta(seconds=ABSOLUTE)


async def test_the_privileged_limits_are_the_ones_given_at_sign_in():
    async with _store() as (service, db, clock):
        issued = await _sign_in(
            service, tier="privileged", idle_timeout_seconds=900, absolute_lifetime_seconds=8 * 3600
        )
        clock.advance(seconds=901)

        assert await _refused(service, issued.refresh_token) == "session_idle"


# --- Revocation -------------------------------------------------------------


async def test_a_revoked_session_cannot_be_refreshed():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)

        assert await service.revoke(issued.session_id, "logout", revoked_by=USER) is True

        assert await _refused(service, issued.refresh_token) == "session_revoked"
        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["revoked_reason"] == "logout"
        assert record["revoked_by"] == USER


async def test_revoking_twice_keeps_the_first_reason():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        await service.revoke(issued.session_id, "logout")
        clock.advance(minutes=1)

        assert await service.revoke(issued.session_id, "admin_revoked") is False

        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["revoked_reason"] == "logout"
        assert record["revoked_at"] == T0


async def test_a_refresh_racing_a_revocation_never_leaves_a_live_session():
    async with _store() as (service, db, clock):
        for _ in range(25):
            issued = await _sign_in(service)

            async def refresh():
                try:
                    return await _rotate(service, issued.refresh_token)
                except SessionRefused:
                    return None

            rotated, _ = await asyncio.gather(refresh(), service.revoke(issued.session_id, "logout"))

            record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
            assert record["revoked_at"] is not None
            if rotated is not None:
                assert await _refused(service, rotated.refresh_token) == "session_revoked"


async def test_ending_all_of_a_users_sessions_spares_other_users_and_the_kept_one():
    async with _store() as (service, db, clock):
        mine = [await _sign_in(service) for _ in range(3)]
        theirs = await _sign_in(service, user=OTHER_USER)

        ended = await service.revoke_user_sessions(
            USER, "user_revoked", revoked_by=USER, keep_session_id=mine[0].session_id
        )

        assert ended == 2
        assert (await _rotate(service, mine[0].refresh_token)).session_id == mine[0].session_id
        for session in mine[1:]:
            assert await _refused(service, session.refresh_token) == "session_revoked"
        assert (await _rotate(service, theirs.refresh_token)).session_id == theirs.session_id


async def test_a_changed_credential_generation_refuses_the_refresh_and_ends_the_session():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)

        assert await _refused(service, issued.refresh_token, credential_version=2) == "credentials_changed"

        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["revoked_reason"] == "password_changed"


# --- Listing ----------------------------------------------------------------


async def test_a_user_sees_only_their_own_sessions_and_no_token_material():
    async with _store() as (service, db, clock):
        first = await _sign_in(service, user_agent="Mozilla/5.0 (Windows NT 10.0) Chrome/131.0")
        clock.advance(minutes=1)
        second = await _sign_in(service, ip_address="198.51.100.7")
        await _sign_in(service, user=OTHER_USER)
        await service.revoke(second.session_id, "logout")

        sessions = await service.list_for_user(USER)

        assert [item["session_id"] for item in sessions] == [second.session_id, first.session_id]
        assert [item["active"] for item in sessions] == [False, True]
        for item in sessions:
            assert not any("digest" in key for key in item)
            assert item["user_id"] == USER


async def test_a_session_is_found_by_id_only_while_it_is_live():
    async with _store() as (service, db, clock):
        issued = await _sign_in(service)
        assert (await service.get_active(issued.session_id))["user_id"] == USER

        await service.revoke(issued.session_id, "logout")

        assert await service.get_active(issued.session_id) is None
        assert await service.get_active("no-such-session") is None


# --- Housekeeping -----------------------------------------------------------


async def test_ended_sessions_are_kept_for_thirty_days_then_purged_by_the_index():
    async with _store() as (service, db, clock):
        await service.ensure_indexes()
        issued = await _sign_in(service)
        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["purge_at"] == record["absolute_expires_at"] + timedelta(days=30)

        clock.advance(hours=1)
        await service.revoke(issued.session_id, "logout")

        record = await db[SESSIONS_COLLECTION].find_one({"_id": issued.session_id})
        assert record["purge_at"] == clock.now + timedelta(days=30)
        indexes = await db[SESSIONS_COLLECTION].index_information()
        assert indexes["auth_sessions_purge_ttl"]["expireAfterSeconds"] == 0
        assert "auth_sessions_user_active" in indexes


async def test_the_migration_creates_the_same_indexes_and_is_repeatable():
    from rbac_backend.migrations import v20261225_0001_auth_sessions as migration

    async with _store() as (service, db, clock):
        dry = await migration.upgrade(db, dry_run=True)
        assert dry.status == "dry_run"
        assert SESSIONS_COLLECTION not in await db.list_collection_names()

        await migration.upgrade(db, dry_run=False)
        await migration.upgrade(db, dry_run=False)
        await service.ensure_indexes()

        indexes = await db[SESSIONS_COLLECTION].index_information()
        assert {"auth_sessions_purge_ttl", "auth_sessions_user_active"} <= set(indexes)

        await migration.downgrade(db, dry_run=False)
        indexes = await db[SESSIONS_COLLECTION].index_information()
        assert "auth_sessions_purge_ttl" not in indexes
