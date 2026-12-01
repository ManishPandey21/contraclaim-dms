"""Circuit breaker for outbound SMTP, shared by every process that sends mail.

The backend and the contract worker send with the same credential, so a
process-local breaker lets each process keep logging in after the provider has
started rejecting the credential. State lives in MongoDB (one small document per
server and credential) and is shared by every process on the deployment.

States, per key:

* closed: fewer than CIRCUIT_FAILURE_THRESHOLD consecutive connection or
  authentication failures. Every send may connect.
* open: no send connects until ``open_until``.
* half-open: the cool-down has passed. Exactly one process claims a probe lease
  (compare-and-set on ``probe_until``) and connects; every other send is
  deferred. A successful probe deletes the document (closed); a failed probe
  re-opens the circuit for another cool-down.

The key is an HMAC of the server and credential under the application secret.
It identifies "this credential" without being reversible or guessable, and it is
never written to a log or a metric. A changed credential is a new key, so a
corrected password is tried at once. Documents expire after STATE_TTL through a
TTL index, so the collection stays bounded.

If MongoDB is unavailable the breaker falls back to process-local state with the
same rules, rather than failing open.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from ..core.config import settings

logger = logging.getLogger(__name__)

COLLECTION = "smtp_circuit_breakers"
CIRCUIT_FAILURE_THRESHOLD = 3
CIRCUIT_COOL_DOWN = timedelta(minutes=15)
PROBE_LEASE = timedelta(minutes=2)
STATE_TTL = timedelta(days=1)
LOCAL_MAX_ENTRIES = 256


def circuit_key(source: str, host: str, port: int, username: Optional[str], password: Optional[str]) -> str:
    secret = (settings.SECRET_KEY or "smtp-circuit").encode("utf-8")
    material = "\0".join([str(source), str(host), str(port), username or "", password or ""]).encode("utf-8")
    return hmac.new(secret, material, hashlib.sha256).hexdigest()[:32]


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


# Process-local fallback, used when no database is available.
_local: Dict[str, Dict[str, Any]] = {}


class SmtpCircuit:
    def __init__(self, db: Any) -> None:
        self.collection: Any = None
        if db is not None:
            try:
                self.collection = db[COLLECTION]
            except Exception:  # noqa: BLE001
                self.collection = None

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    async def acquire(self, key: str, now: datetime) -> Optional[datetime]:
        """None when this send may connect; otherwise when the circuit may next allow one."""
        if self.collection is not None:
            try:
                return await self._acquire_shared(key, now)
            except Exception as exc:  # noqa: BLE001
                logger.warning("SMTP circuit state unavailable, using process-local state: %s", type(exc).__name__)
        return self._acquire_local(key, now)

    async def record_success(self, key: str) -> None:
        _local.pop(key, None)
        if self.collection is not None:
            try:
                await self.collection.delete_one({"_id": key})
            except Exception as exc:  # noqa: BLE001
                logger.warning("SMTP circuit state unavailable on success: %s", type(exc).__name__)

    async def record_failure(self, key: str, now: datetime) -> bool:
        """Count one failure. True when this failure opened (or re-opened) the circuit."""
        if self.collection is not None:
            try:
                return await self._record_failure_shared(key, now)
            except Exception as exc:  # noqa: BLE001
                logger.warning("SMTP circuit state unavailable on failure: %s", type(exc).__name__)
        return self._record_failure_local(key, now)

    # ------------------------------------------------------------------ #
    # MongoDB
    # ------------------------------------------------------------------ #
    async def _acquire_shared(self, key: str, now: datetime) -> Optional[datetime]:
        doc = await self.collection.find_one({"_id": key})
        if not doc or int(doc.get("failures") or 0) < CIRCUIT_FAILURE_THRESHOLD or doc.get("open_until") is None:
            return None
        open_until = _aware(doc["open_until"])
        if open_until is not None and open_until > now:
            return open_until
        claimed = await self.collection.find_one_and_update(
            {
                "_id": key,
                "open_until": {"$lte": now},
                "$or": [{"probe_until": None}, {"probe_until": {"$lte": now}}],
            },
            {"$set": {"probe_until": now + PROBE_LEASE, "updated_at": now}},
        )
        if claimed is not None:
            return None  # this process probes
        return now + PROBE_LEASE

    async def _record_failure_shared(self, key: str, now: datetime) -> bool:
        from pymongo import ReturnDocument

        doc = await self.collection.find_one_and_update(
            {"_id": key},
            {
                "$inc": {"failures": 1},
                "$set": {"updated_at": now, "expires_at": now + STATE_TTL},
                "$setOnInsert": {"created_at": now, "open_until": None, "probe_until": None},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        failures = int(doc.get("failures") or 0)
        if failures < CIRCUIT_FAILURE_THRESHOLD:
            return False
        # Open, or re-open after a failed half-open probe. Only a closed or
        # half-open circuit is (re)opened, so concurrent failures do not keep
        # pushing the cool-down forward.
        result = await self.collection.update_one(
            {"_id": key, "$or": [{"open_until": None}, {"open_until": {"$lte": now}}]},
            {"$set": {"open_until": now + CIRCUIT_COOL_DOWN, "probe_until": None}},
        )
        return bool(getattr(result, "modified_count", 0))

    # ------------------------------------------------------------------ #
    # Process-local fallback
    # ------------------------------------------------------------------ #
    @staticmethod
    def _prune(now: datetime) -> None:
        for stale in [k for k, v in _local.items() if v["updated_at"] + STATE_TTL < now]:
            _local.pop(stale, None)
        while len(_local) >= LOCAL_MAX_ENTRIES:
            _local.pop(min(_local, key=lambda k: _local[k]["updated_at"]))

    def _acquire_local(self, key: str, now: datetime) -> Optional[datetime]:
        state = _local.get(key)
        if not state or state["failures"] < CIRCUIT_FAILURE_THRESHOLD or state["open_until"] is None:
            return None
        if state["open_until"] > now:
            return state["open_until"]
        probe_until = state.get("probe_until")
        if probe_until is None or probe_until <= now:
            state["probe_until"] = now + PROBE_LEASE
            return None
        return probe_until

    def _record_failure_local(self, key: str, now: datetime) -> bool:
        if key not in _local:
            self._prune(now)
        state = _local.setdefault(key, {"failures": 0, "open_until": None, "probe_until": None, "updated_at": now})
        state["failures"] += 1
        state["updated_at"] = now
        if state["failures"] < CIRCUIT_FAILURE_THRESHOLD:
            return False
        if state["open_until"] is None or state["open_until"] <= now:
            state["open_until"] = now + CIRCUIT_COOL_DOWN
            state["probe_until"] = None
            return True
        return False
