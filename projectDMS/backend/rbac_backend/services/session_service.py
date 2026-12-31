"""Durable sign-in sessions with a single-use, rotating refresh token.

One document per sign-in, in ``auth_sessions``. It is the authority for whether
a session may continue: its absolute limit, its idle limit, whether it was
revoked, and the keyed digest of the one refresh token that is valid now. The
runtime Redis keeps only a derived liveness key for the per-request check; if
that store is lost, this record rebuilds it and a revoked session stays revoked.

Nothing here decides what a user may do. Roles, scope and allocations are read
from the entitlement store on every request (``core/security.py``); a session
names an identity and how long its proof lasts, and nothing else.

Rotation is one ``find_one_and_update`` whose filter names the presented
token's digest, so of any number of simultaneous uses exactly one can match.
A token that was already consumed ends the session. The single tolerance is the
immediately previous token, once, within ``retry_window_seconds`` of the
rotation: a response that never reached the browser. It does not hide a stolen
token - the party whose token was superseded presents it on their next refresh,
outside the window, and that ends the session.

The refresh token is ``<session id>.<secret>``. Only ``HMAC-SHA256(key, token)``
is stored; neither this module nor its callers may log or persist the token.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from pymongo import ReturnDocument

SESSIONS_COLLECTION = "auth_sessions"

#: How long an ended session stays listed (Security & Sessions) before the TTL index removes it.
RETENTION = timedelta(days=30)
#: A consumed token older than this many rotations is no longer told apart from a forged one.
CONSUMED_DIGESTS_KEPT = 200
DEFAULT_RETRY_WINDOW_SECONDS = 10
MAX_TOKEN_LENGTH = 512
MAX_USER_AGENT_LENGTH = 400

INDEXES: List[Dict[str, Any]] = [
    {
        "collection": SESSIONS_COLLECTION,
        "keys": [("user_id", 1), ("revoked_at", 1), ("created_at", -1)],
        "name": "auth_sessions_user_active",
    },
    {
        "collection": SESSIONS_COLLECTION,
        "keys": [("purge_at", 1)],
        "name": "auth_sessions_purge_ttl",
        "expireAfterSeconds": 0,
    },
]

#: Fields of the record that are safe to show to the session's owner.
_PUBLIC_FIELDS = (
    "user_id",
    "tier",
    "idle_timeout_seconds",
    "auth_method",
    "created_at",
    "last_activity_at",
    "idle_expires_at",
    "absolute_expires_at",
    "ip_created",
    "ip_last",
    "user_agent",
    "revoked_at",
    "revoked_reason",
)


#: What the holder of an ended session is told, by the reason it was ended.
_REVOCATION_CODES = {
    "reuse_detected": "reuse_detected",
    "password_changed": "credentials_changed",
    "password_reset": "credentials_changed",
    "account_inactive": "account_inactive",
}


class SessionRefused(Exception):
    """A refresh was refused. ``code`` says why, in the API's own vocabulary."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class IssuedSession:
    """A session and the refresh token that is valid for it now."""

    session_id: str
    refresh_token: str
    record: Dict[str, Any]


def utc_now() -> datetime:
    """Naive UTC, the form MongoDB returns and the rest of this codebase stores."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SessionService:
    def __init__(
        self,
        db: Any,
        *,
        digest_key: bytes,
        clock: Callable[[], datetime] = utc_now,
        retry_window_seconds: int = DEFAULT_RETRY_WINDOW_SECONDS,
    ) -> None:
        if not digest_key:
            raise ValueError("a refresh-token digest key is required")
        self._collection = db[SESSIONS_COLLECTION]
        self._digest_key = bytes(digest_key)
        self._clock = clock
        self.retry_window_seconds = int(retry_window_seconds)

    # ------------------------------------------------------------------
    # Tokens
    # ------------------------------------------------------------------
    def digest(self, refresh_token: str) -> str:
        return hmac.new(self._digest_key, refresh_token.encode("utf-8"), hashlib.sha256).hexdigest()

    @staticmethod
    def _new_token(session_id: str) -> str:
        return f"{session_id}.{secrets.token_urlsafe(32)}"

    @staticmethod
    def session_id_of(refresh_token: Any) -> Optional[str]:
        """The session a refresh token names, or ``None`` when it is not one."""
        if not isinstance(refresh_token, str) or not 0 < len(refresh_token) <= MAX_TOKEN_LENGTH:
            return None
        session_id, separator, secret = refresh_token.partition(".")
        if not separator or not session_id or not secret:
            return None
        return session_id

    # ------------------------------------------------------------------
    # Issue
    # ------------------------------------------------------------------
    async def create(
        self,
        *,
        user_id: str,
        tier: str,
        credential_version: int,
        auth_method: str,
        ip_address: Optional[str],
        user_agent: Optional[str],
        idle_timeout_seconds: int,
        absolute_lifetime_seconds: int,
    ) -> IssuedSession:
        now = self._clock()
        session_id = secrets.token_urlsafe(16)
        refresh_token = self._new_token(session_id)
        absolute_expires_at = now + timedelta(seconds=int(absolute_lifetime_seconds))
        record: Dict[str, Any] = {
            "_id": session_id,
            "user_id": str(user_id),
            "tier": str(tier),
            "created_at": now,
            "absolute_expires_at": absolute_expires_at,
            "idle_timeout_seconds": int(idle_timeout_seconds),
            "last_activity_at": now,
            "idle_expires_at": min(now + timedelta(seconds=int(idle_timeout_seconds)), absolute_expires_at),
            "refresh_digest": self.digest(refresh_token),
            "previous_digest": None,
            "consumed_digests": [],
            "rotated_at": now,
            "retry_used": False,
            "rotation_count": 0,
            "cred_v": int(credential_version),
            "auth_method": str(auth_method),
            "auth_time": now,
            "ip_created": ip_address,
            "ip_last": ip_address,
            "user_agent": (user_agent or "")[:MAX_USER_AGENT_LENGTH],
            "revoked_at": None,
            "revoked_reason": None,
            "revoked_by": None,
            "purge_at": absolute_expires_at + RETENTION,
        }
        await self._collection.insert_one(record)
        return IssuedSession(session_id, refresh_token, record)

    # ------------------------------------------------------------------
    # Rotate
    # ------------------------------------------------------------------
    async def rotate(
        self,
        refresh_token: str,
        *,
        ip_address: Optional[str],
        credential_version: int,
        activity_at: Optional[datetime] = None,
    ) -> IssuedSession:
        """Consume ``refresh_token`` and issue its successor, or raise ``SessionRefused``.

        ``credential_version`` is the user's CURRENT generation, read by the
        caller from the user record; it is part of the atomic match, so a
        session opened under an earlier password can never be renewed.
        ``activity_at`` is the last user-driven request the caller knows of.
        The refresh itself is never activity.
        """
        session_id = self.session_id_of(refresh_token)
        if session_id is None:
            raise SessionRefused("invalid_token")
        if activity_at is not None:
            await self.record_activity(session_id, activity_at)

        now = self._clock()
        presented = self.digest(refresh_token)
        successor = self._new_token(session_id)
        live = {
            "_id": session_id,
            "revoked_at": None,
            "absolute_expires_at": {"$gt": now},
            "idle_expires_at": {"$gt": now},
            "cred_v": int(credential_version),
        }
        record = await self._collection.find_one_and_update(
            {**live, "refresh_digest": presented},
            {
                "$set": {
                    "refresh_digest": self.digest(successor),
                    "previous_digest": presented,
                    "rotated_at": now,
                    "retry_used": False,
                    "ip_last": ip_address,
                },
                "$push": {"consumed_digests": {"$each": [presented], "$slice": -CONSUMED_DIGESTS_KEPT}},
                "$inc": {"rotation_count": 1},
            },
            return_document=ReturnDocument.AFTER,
        )
        if record is not None:
            return IssuedSession(session_id, successor, record)

        # A response lost in transit: the immediately previous token, once, and
        # only inside the window. The token issued by the rotation it retries is
        # superseded here and becomes a consumed token like any other.
        if self.retry_window_seconds > 0:
            record = await self._collection.find_one_and_update(
                {
                    **live,
                    "previous_digest": presented,
                    "retry_used": False,
                    "rotated_at": {"$gt": now - timedelta(seconds=self.retry_window_seconds)},
                },
                [
                    {
                        "$set": {
                            "consumed_digests": {
                                "$slice": [
                                    {"$concatArrays": ["$consumed_digests", ["$refresh_digest"]]},
                                    -CONSUMED_DIGESTS_KEPT,
                                ]
                            },
                            "refresh_digest": self.digest(successor),
                            "retry_used": True,
                            "ip_last": ip_address,
                            "rotation_count": {"$add": ["$rotation_count", 1]},
                        }
                    }
                ],
                return_document=ReturnDocument.AFTER,
            )
            if record is not None:
                return IssuedSession(session_id, successor, record)

        raise SessionRefused(await self._refusal(session_id, presented, int(credential_version), now))

    async def _refusal(self, session_id: str, presented: str, credential_version: int, now: datetime) -> str:
        """Why a rotation did not match, ending the session where the reason calls for it."""
        record = await self._collection.find_one({"_id": session_id})
        if record is None:
            return "invalid_token"
        known = presented == record.get("refresh_digest") or presented in (record.get("consumed_digests") or [])
        if not known:
            # Not a token this session ever issued. Refused, but it must not end
            # the session: the session id is not a secret.
            return "invalid_token"
        if record.get("revoked_at") is not None:
            # Only someone holding a token this session issued gets this far,
            # so they may be told why it ended: the person whose session was
            # ended for their security should hear that, not a bare "ended".
            return _REVOCATION_CODES.get(str(record.get("revoked_reason") or ""), "session_revoked")
        if presented != record.get("refresh_digest"):
            await self._revoke(session_id, "reuse_detected", None, now)
            return "reuse_detected"
        if record["absolute_expires_at"] <= now:
            await self._revoke(session_id, "absolute_timeout", None, now)
            return "session_expired"
        if record["idle_expires_at"] <= now:
            await self._revoke(session_id, "idle_timeout", None, now)
            return "session_idle"
        if record.get("cred_v") != credential_version:
            await self._revoke(session_id, "password_changed", None, now)
            return "credentials_changed"
        # The record changed between the two reads (a concurrent rotation won).
        # The presented token is the current one again only if that rotation was
        # itself undone, which nothing does; treat it as what it is - a retry
        # the window did not admit.
        await self._revoke(session_id, "reuse_detected", None, now)
        return "reuse_detected"

    # ------------------------------------------------------------------
    # Activity
    # ------------------------------------------------------------------
    async def record_activity(self, session_id: str, at: datetime) -> bool:
        """Move the idle limit forward for a user-driven request at ``at``.

        ``at`` may lie in the past: the caller learns of activity from the
        runtime store and reports it with the next refresh. What counts is
        whether the session was still live AT that moment, so activity that
        happened after the idle or absolute limit had passed never revives it.
        A revoked session is left as it is, and a time in the future is
        clamped to now.
        """
        at = min(at, self._clock())
        result = await self._collection.update_one(
            {
                "_id": session_id,
                "revoked_at": None,
                "absolute_expires_at": {"$gt": at},
                "idle_expires_at": {"$gt": at},
                "last_activity_at": {"$lte": at},
            },
            [
                {
                    "$set": {
                        "last_activity_at": at,
                        "idle_expires_at": {
                            "$min": [
                                {"$add": [at, {"$multiply": ["$idle_timeout_seconds", 1000]}]},
                                "$absolute_expires_at",
                            ]
                        },
                    }
                }
            ],
        )
        return result.matched_count == 1

    # ------------------------------------------------------------------
    # Revoke
    # ------------------------------------------------------------------
    async def revoke(self, session_id: str, reason: str, *, revoked_by: Optional[str] = None) -> bool:
        """End one session. ``False`` when it was already ended (the first reason stands)."""
        return await self._revoke(session_id, reason, revoked_by, self._clock())

    async def _revoke(self, session_id: str, reason: str, revoked_by: Optional[str], now: datetime) -> bool:
        result = await self._collection.update_one(
            {"_id": session_id, "revoked_at": None},
            {"$set": self._revocation(reason, revoked_by, now)},
        )
        return result.modified_count == 1

    async def adopt_credential_version(self, session_id: str, credential_version: int) -> Optional[Dict[str, Any]]:
        """Carry one live session over to the user's new credential generation.

        For the session in which the person has just proved the old password
        and set a new one, and for no other: every other session of theirs
        stays on the old generation and can no longer be renewed.
        """
        now = self._clock()
        return await self._collection.find_one_and_update(
            {
                "_id": session_id,
                "revoked_at": None,
                "absolute_expires_at": {"$gt": now},
                "idle_expires_at": {"$gt": now},
            },
            {"$set": {"cred_v": int(credential_version)}},
            return_document=ReturnDocument.AFTER,
        )

    async def revoke_by_token(self, refresh_token: Any, reason: str) -> Optional[str]:
        """End the session ``refresh_token`` belongs to; its user id, or ``None``.

        Any token the session ever issued proves the caller holds (or held) it,
        which is enough to end it. A token that was never this session's ends
        nothing, so a session id alone cannot sign someone else out.
        """
        session_id = self.session_id_of(refresh_token)
        if session_id is None:
            return None
        presented = self.digest(refresh_token)
        record = await self._collection.find_one(
            {
                "_id": session_id,
                "$or": [
                    {"refresh_digest": presented},
                    {"previous_digest": presented},
                    {"consumed_digests": presented},
                ],
            },
            {"user_id": 1},
        )
        if record is None:
            return None
        await self._revoke(session_id, reason, record["user_id"], self._clock())
        return record["user_id"]

    async def revoke_user_sessions(
        self,
        user_id: str,
        reason: str,
        *,
        revoked_by: Optional[str] = None,
        keep_session_id: Optional[str] = None,
    ) -> int:
        """End every live session of ``user_id`` except ``keep_session_id``; returns how many."""
        query: Dict[str, Any] = {"user_id": str(user_id), "revoked_at": None}
        if keep_session_id:
            query["_id"] = {"$ne": keep_session_id}
        result = await self._collection.update_many(
            query, {"$set": self._revocation(reason, revoked_by, self._clock())}
        )
        return int(result.modified_count)

    @staticmethod
    def _revocation(reason: str, revoked_by: Optional[str], now: datetime) -> Dict[str, Any]:
        return {
            "revoked_at": now,
            "revoked_reason": str(reason),
            "revoked_by": revoked_by,
            "purge_at": now + RETENTION,
        }

    async def claim_security_notice(self, session_id: str) -> Optional[str]:
        """The owner's user id, the first time only, for a session ended for reuse.

        A session ended this way refuses every later attempt with the same
        answer; its owner is told once.
        """
        record = await self._collection.find_one_and_update(
            {"_id": session_id, "revoked_reason": "reuse_detected", "security_notice_at": None},
            {"$set": {"security_notice_at": self._clock()}},
            projection={"user_id": 1},
        )
        return str(record["user_id"]) if record and record.get("user_id") else None

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------
    async def owner_of(self, session_id: str) -> Optional[Dict[str, Any]]:
        """``user_id`` and ``created_at`` of a session in any state, or ``None``."""
        return await self._collection.find_one({"_id": session_id}, {"user_id": 1, "created_at": 1})

    async def get_active(self, session_id: str) -> Optional[Dict[str, Any]]:
        """The session's public view while it is live, else ``None``."""
        now = self._clock()
        record = await self._collection.find_one(
            {
                "_id": session_id,
                "revoked_at": None,
                "absolute_expires_at": {"$gt": now},
                "idle_expires_at": {"$gt": now},
            }
        )
        return self._public(record, now) if record else None

    async def list_for_user(self, user_id: str) -> List[Dict[str, Any]]:
        """A user's sessions, newest first: live ones and those ended in the retention period."""
        now = self._clock()
        cursor = self._collection.find({"user_id": str(user_id)}).sort("created_at", -1)
        return [self._public(record, now) async for record in cursor]

    @staticmethod
    def _public(record: Dict[str, Any], now: datetime) -> Dict[str, Any]:
        view = {field: record.get(field) for field in _PUBLIC_FIELDS}
        view["session_id"] = record["_id"]
        view["active"] = (
            record.get("revoked_at") is None
            and record["absolute_expires_at"] > now
            and record["idle_expires_at"] > now
        )
        return view

    # ------------------------------------------------------------------
    # Indexes
    # ------------------------------------------------------------------
    async def ensure_indexes(self) -> None:
        for index in INDEXES:
            options = {key: value for key, value in index.items() if key not in {"collection", "keys"}}
            await self._collection.create_index(index["keys"], **options)
