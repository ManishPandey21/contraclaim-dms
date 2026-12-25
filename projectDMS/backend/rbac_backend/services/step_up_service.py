from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

from fastapi import Depends, HTTPException, Request, status
import jwt
from jwt import PyJWTError as JWTError

from ..core.config import settings
from ..core.database import get_db
from ..core.security import CurrentUser, get_current_user, verify_password
from .credential_fields import (
    CREDENTIAL_VERSION_CLAIM,
    credential_version as stored_credential_version,
    stored_password_hash,
    token_credential_version,
)
from ..services.audit_event_service import AuditEventService


#: Kept for callers that report the lifetime in minutes; the setting is the source.
STEP_UP_TTL_MINUTES = 5
WILDCARD_ACTION = "*"
#: The last signature on a letter, on whichever route records it.
LETTER_FINAL_APPROVAL_ACTION = "letters.final_approve"
STEP_UP_ATTEMPT_LIMIT = (5, 300)  # password attempts per user, per seconds


def step_up_ttl_seconds() -> int:
    return max(1, int(settings.AUTH_STEP_UP_TTL_SECONDS))


class StepUpService:
    """Issues and verifies short-lived tokens for dangerous actions."""

    def __init__(self, db: Any = None) -> None:
        self.db = db
        self.audit_service = AuditEventService(db)

    def create_token(
        self,
        *,
        user_id: str,
        action: str,
        credential_version: int = 0,
        session_id: Optional[str] = None,
    ) -> str:
        if not str(action or "").strip() or str(action).strip() == WILDCARD_ACTION:
            # A token is proof for one named action. There is no "any action".
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Step-up verification must name the action it is for",
            )
        now = datetime.utcnow()
        payload = {
            "sub": str(user_id),
            "typ": "step_up",
            "action": str(action),
            # Bound to the password generation it was proven with.
            CREDENTIAL_VERSION_CLAIM: credential_version,
            "iat": int(now.timestamp()),
            "exp": now + timedelta(seconds=step_up_ttl_seconds()),
        }
        if session_id:
            # Bound to the session it was proven in: lifted out of that
            # browser, it proves nothing anywhere else.
            payload["sid"] = str(session_id)
        return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM)

    def verify_token(
        self,
        *,
        token: str,
        user_id: str,
        action: str,
        credential_version: int = 0,
        session_id: Optional[str] = None,
    ) -> None:
        try:
            payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        except JWTError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Step-up verification is required for this action",
            ) from exc
        if payload.get("typ") != "step_up" or str(payload.get("sub")) != str(user_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Step-up token is not valid for this user",
            )
        # A password change makes every earlier step-up token stale; a token
        # without the claim is generation 0 and only valid while the user is.
        if token_credential_version(payload) != credential_version:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Step-up token is no longer valid; verify again",
            )
        token_action = str(payload.get("action") or "")
        if token_action != str(action) or token_action == WILDCARD_ACTION:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Step-up token is not valid for this action",
            )
        issued_at, expires_at = payload.get("iat"), payload.get("exp")
        if not isinstance(issued_at, int) or not isinstance(expires_at, int) or (
            expires_at - issued_at > step_up_ttl_seconds()
        ):
            # Issued with a longer life than this deployment now grants.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Step-up verification is required for this action",
            )
        # Under a renewable session the token must have been issued in this
        # very session. A token that names a session is never accepted outside it.
        token_session = payload.get("sid")
        if (session_id or token_session) and token_session != session_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Step-up verification is required for this action",
            )

    async def issue_after_password(
        self,
        *,
        current_user: CurrentUser,
        password: str,
        action: str,
        session_id: Optional[str] = None,
    ) -> str:
        if self.db is None:
            raise HTTPException(status_code=500, detail="Database is required for step-up")
        if not str(action or "").strip() or str(action).strip() == WILDCARD_ACTION:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Step-up verification must name the action it is for",
            )
        # Every attempt counts, right or wrong: this route checks a password
        # for a signed-in browser, which is exactly what guessing looks like.
        from ..utils.rate_limiter import RateLimiter

        await RateLimiter(scope="step-up").check_client_limit(
            f"user:{current_user.id}",
            max_requests=STEP_UP_ATTEMPT_LIMIT[0],
            window_seconds=STEP_UP_ATTEMPT_LIMIT[1],
        )
        user_doc = await self.db.users.find_one({"_id": self._id_lookup(current_user.id)})
        if not user_doc:
            user_doc = await self.db.users.find_one({"email": current_user.email})
        hashed = stored_password_hash(user_doc)
        if not hashed or not verify_password(password, hashed):
            await self.audit_service.emit(
                action="security.step_up_failed",
                actor_id=current_user.id,
                resource_type="step_up",
                result="deny",
                reason="invalid_password",
                metadata={"step_up_action": action},
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid password")
        token = self.create_token(
            user_id=current_user.id,
            action=action,
            credential_version=stored_credential_version(user_doc),
            session_id=session_id,
        )
        await self.audit_service.emit(
            action="security.step_up_issued",
            actor_id=current_user.id,
            resource_type="step_up",
            result="success",
            metadata={"step_up_action": action, "ttl_seconds": step_up_ttl_seconds()},
        )
        return token

    @staticmethod
    def _id_lookup(value: str) -> Any:
        try:
            from bson import ObjectId

            return ObjectId(str(value))
        except Exception:
            return str(value)


async def require_step_up(
    request: Request,
    current_user: CurrentUser,
    *,
    action: str,
    db: Any = None,
) -> None:
    token: Optional[str] = request.headers.get("x-step-up-token")
    if not token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Step-up verification is required for this action",
        )
    StepUpService(db).verify_token(
        token=token,
        user_id=current_user.id,
        action=action,
        credential_version=current_user.credential_version,
        session_id=getattr(getattr(request, "state", None), "auth_session_id", None),
    )


def step_up_dependency(action: str):
    """FastAPI dependency factory for routes that require recent step-up auth."""

    async def _dependency(
        request: Request,
        current_user: CurrentUser = Depends(get_current_user),
        db: Any = Depends(get_db),
    ) -> None:
        await require_step_up(request, current_user, action=action, db=db)

    safe_name = str(action).replace(".", "_").replace(":", "_").replace("-", "_")
    _dependency.__name__ = f"require_step_up_{safe_name}"
    return _dependency
