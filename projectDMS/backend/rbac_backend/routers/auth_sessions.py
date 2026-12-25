"""Renewable sessions: sign in, renew, sign out, and see or end your own sessions.

These routes exist only while ``AUTH_REFRESH_SESSIONS_ENABLED`` is on; with it
off each answers 404 and the earlier sign-in routes are unchanged.

A session is one durable record (``services/session_service.py``). The browser
holds three cookies for it (``core/session_cookies.py``) and no token is ever
returned in a response body, so script on the page has nothing to read or
store. Renewal presents the refresh cookie alone: it needs no access token,
because it runs exactly when the access token has expired.

What renewal never does is count as use. The idle limit moves only when the
client reports how long ago the person last did something; a tab left open
that keeps renewing still reaches its idle limit.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..core.config import settings
from ..core.csrf import set_session_csrf_cookie
from ..core.database import get_db
from ..core.security import (
    CurrentUser,
    _principal_from_user_document,
    _user_by_id,
    _without_revoked_roles,
    get_current_user,
)
from ..core.session_cookies import clear_session_cookies, refresh_cookie_name, set_session_cookies
from ..core.session_tokens import access_ttl_seconds, issue_access_token, session_service
from ..models.user_models import LoginRequest, UserResponse
from ..services import security_email_service
from ..services.credential_fields import credential_version
from ..services.session_service import SessionRefused, SessionService, utc_now
from ..utils.error_handler import BaseDomainError, handle_exceptions
from ..utils.rate_limiter import RateLimiter
from .auth import AuthController, get_auth_controller

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth")

TIER_STANDARD = "standard"
TIER_PRIVILEGED = "privileged"
PRIVILEGED_ACCOUNT_TYPES = frozenset({"contraclaim_staff"})
PRIVILEGED_ROLES = frozenset({"superadmin"})

REFRESH_IP_LIMIT = (120, 60)  # requests, seconds
REFRESH_SESSION_LIMIT = (20, 60)

#: What the person is told. The code beside it tells the client which notice to show.
_REFUSAL_MESSAGES = {
    "no_session": "You are not signed in",
    "invalid_token": "You are not signed in",
    "session_expired": "Your session has reached its time limit. Please sign in again",
    "session_idle": "You were signed out after a period of inactivity",
    "session_revoked": "This session has been ended. Please sign in again",
    "reuse_detected": "This session was ended for your security. Please sign in again",
    "credentials_changed": "Your password was changed. Please sign in again",
    "account_inactive": "This account is not active",
}


class SessionState(BaseModel):
    session_id: str
    tier: str
    access_expires_in: int
    idle_timeout_seconds: int
    idle_expires_at: datetime
    absolute_expires_at: datetime
    server_time: datetime
    #: The value to send back in ``X-CSRF-Token``, given whenever a new one is
    #: issued. The cookie carries it too, but a page served from another host
    #: of this site than the API cannot read that cookie.
    csrf_token: Optional[str] = None


class SessionLoginResponse(BaseModel):
    user: UserResponse
    session: SessionState


class RefreshRequest(BaseModel):
    #: Seconds since the person last did something in this browser. Omitted
    #: when the client has nothing to report; renewing is not itself activity.
    idle_seconds: Optional[int] = Field(default=None, ge=0, le=7 * 24 * 3600)


class SessionSummary(BaseModel):
    session_id: str
    current: bool
    active: bool
    created_at: datetime
    last_activity_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    ip_created: Optional[str] = None
    ip_last: Optional[str] = None
    user_agent: Optional[str] = None
    auth_method: Optional[str] = None
    revoked_at: Optional[datetime] = None
    revoked_reason: Optional[str] = None


def require_renewable_sessions() -> None:
    if not settings.AUTH_REFRESH_SESSIONS_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def session_tier(principal: CurrentUser) -> str:
    """Accounts that can act across organisations get the shorter limits."""
    if principal.account_type in PRIVILEGED_ACCOUNT_TYPES or PRIVILEGED_ROLES & set(principal.roles):
        return TIER_PRIVILEGED
    return TIER_STANDARD


def tier_limits(tier: str) -> tuple[int, int]:
    """``(idle, absolute)`` seconds for a tier."""
    if tier == TIER_PRIVILEGED:
        return (
            int(settings.AUTH_PRIVILEGED_SESSION_IDLE_SECONDS),
            int(settings.AUTH_PRIVILEGED_SESSION_ABSOLUTE_SECONDS),
        )
    return int(settings.AUTH_SESSION_IDLE_SECONDS), int(settings.AUTH_SESSION_ABSOLUTE_SECONDS)


def _state(
    record: Dict[str, Any], session_id: str, now: datetime, *, csrf_token: Optional[str] = None
) -> SessionState:
    return SessionState(
        csrf_token=csrf_token,
        session_id=session_id,
        tier=record["tier"],
        access_expires_in=access_ttl_seconds(),
        idle_timeout_seconds=int(
            record.get("idle_timeout_seconds") or tier_limits(record["tier"])[0]
        ),
        idle_expires_at=record["idle_expires_at"],
        absolute_expires_at=record["absolute_expires_at"],
        server_time=now,
    )


def _client_ip(request: Request) -> Optional[str]:
    return request.client.host if request.client else None


def _refused(code: str) -> JSONResponse:
    """401 that also removes the cookies: the session they name is over."""
    response = JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={"detail": _REFUSAL_MESSAGES.get(code, "You are not signed in"), "code": code},
    )
    clear_session_cookies(response)
    return response


async def _tell_the_owner_once(db, store, session_id: Optional[str]) -> None:
    """Email the owner of a session ended for reuse; never fails the refusal."""
    try:
        owner = await store.claim_security_notice(session_id) if session_id else None
        if owner:
            security_email_service.notify(db, owner, security_email_service.SESSION_ENDED_FOR_SECURITY)
    except Exception:
        logger.exception("Could not send the security notice for session %s", session_id)


def _unavailable(exc: Exception) -> HTTPException:
    """The store could not answer. Not a sign-out: the cookies are left alone."""
    logger.error("Session store unavailable: %s", exc)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Authentication service temporarily unavailable",
        headers={"Retry-After": "5"},
    )


async def _audit(controller: AuthController, event: str, user_id: Optional[str], message: str, **details: Any) -> None:
    """Record an event. State has already changed, so a failed write is logged, never raised."""
    try:
        await controller.audit_logger.log_event(event, user_id, message, resource_type="session", **details)
    except Exception:
        logger.exception("Audit write failed for %s (user=%s)", event, user_id)


def _current_session_id(request: Request) -> str:
    session_id = getattr(request.state, "auth_session_id", None)
    if not session_id:
        # Authenticated some other way (a bearer token): there is no session to act on.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate credentials")
    return session_id


async def open_session(db, document: Dict[str, Any], request: Request, response: Response, *, auth_method: str):
    """Open a session for an already authenticated user record and set its cookies.

    The one place a session begins, whichever way the person proved who they
    are. Returns ``(issued session, tier, now)``.
    """
    principal = _principal_from_user_document(await _without_revoked_roles(db, document), document.get("email"))
    tier = session_tier(principal)
    idle_seconds, absolute_seconds = tier_limits(tier)
    store = session_service(db)
    user_id = str(document["_id"])
    generation = credential_version(document)

    # Signing in again in the same browser ends the session it replaces.
    await store.revoke_by_token(request.cookies.get(refresh_cookie_name()), "superseded")
    issued = await store.create(
        user_id=user_id,
        tier=tier,
        credential_version=generation,
        auth_method=auth_method,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        idle_timeout_seconds=idle_seconds,
        absolute_lifetime_seconds=absolute_seconds,
    )
    now = utc_now()
    request.state.issued_csrf_token = set_session_cookies(
        response,
        session_id=issued.session_id,
        access_token=issue_access_token(user_id=user_id, session_id=issued.session_id, credential_version=generation),
        access_ttl_seconds=access_ttl_seconds(),
        refresh_token=issued.refresh_token,
        absolute_expires_at=issued.record["absolute_expires_at"],
        now=now,
    )
    return issued, tier, now


@router.post("/login", response_model=SessionLoginResponse, dependencies=[Depends(require_renewable_sessions)])
@handle_exceptions
async def login(
    login_data: LoginRequest,
    request: Request,
    response: Response,
    db=Depends(get_db),
    controller: AuthController = Depends(get_auth_controller),
):
    """Check the credentials and open a session. The tokens travel as cookies only."""
    client_ip = _client_ip(request)
    try:
        user = await controller.verify_credentials(login_data, client_ip)
        document = await _user_by_id(db, user.id)
        if document is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")
        if credential_version(document) != user.credential_version:
            # The password changed between the check and now: what was verified is stale.
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")
        issued, tier, now = await open_session(db, document, request, response, auth_method="password")
    except (BaseDomainError, HTTPException):
        raise
    except Exception as exc:
        logger.error("Sign-in failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Authentication service temporarily unavailable",
        ) from exc

    try:
        await controller.user_service.update_last_login(user.id)
    except Exception:
        logger.exception("Could not record the sign-in time for user %s", user.id)
    await _audit(
        controller,
        "login_success",
        user.id,
        f"User {user.email} authenticated successfully",
        resource_id=issued.session_id,
        client_ip=client_ip,
        session_id=issued.session_id,
        tier=tier,
    )
    return SessionLoginResponse(
        user=await controller._build_user_response(user),
        session=_state(
            issued.record, issued.session_id, now, csrf_token=getattr(request.state, "issued_csrf_token", None)
        ),
    )


@router.post("/refresh", response_model=SessionState, dependencies=[Depends(require_renewable_sessions)])
@handle_exceptions
async def refresh(
    request: Request,
    response: Response,
    payload: Optional[RefreshRequest] = None,
    db=Depends(get_db),
    controller: AuthController = Depends(get_auth_controller),
):
    """Exchange the refresh cookie for a new one and a new access token."""
    client_ip = _client_ip(request)
    refresh_token = request.cookies.get(refresh_cookie_name())
    if not refresh_token:
        return _refused("no_session")
    session_id = SessionService.session_id_of(refresh_token)
    if session_id is None:
        return _refused("invalid_token")

    limiter = RateLimiter(scope="auth-refresh")
    await limiter.check_ip_limit(client_ip, max_requests=REFRESH_IP_LIMIT[0], window_seconds=REFRESH_IP_LIMIT[1])
    await limiter.check_client_limit(
        f"session:{session_id}", max_requests=REFRESH_SESSION_LIMIT[0], window_seconds=REFRESH_SESSION_LIMIT[1]
    )

    store = session_service(db)
    user_id: Optional[str] = None
    try:
        owner = await store.owner_of(session_id)
        if owner is None:
            return _refused("invalid_token")
        user_id = owner["user_id"]
        user = await _user_by_id(db, user_id)
        if not user or user.get("disabled"):
            await store.revoke(session_id, "account_inactive")
            await _audit(controller, "token_refresh_failed", user_id, "Session renewal refused: account_inactive",
                         level="warning", resource_id=session_id, client_ip=client_ip)
            return _refused("account_inactive")
        not_before = int(settings.AUTH_SESSIONS_NOT_BEFORE or 0)
        if not_before and owner["created_at"] < datetime.utcfromtimestamp(not_before):
            await store.revoke(session_id, "sign_in_cutoff")
            return _refused("session_revoked")

        now = utc_now()
        activity_at = None
        if payload is not None and payload.idle_seconds is not None:
            activity_at = now - timedelta(seconds=payload.idle_seconds)
        issued = await store.rotate(
            refresh_token,
            ip_address=client_ip,
            credential_version=credential_version(user),
            activity_at=activity_at,
        )
    except SessionRefused as refusal:
        reuse = refusal.code == "reuse_detected"
        await _audit(
            controller,
            "refresh_token_reuse" if reuse else "token_refresh_failed",
            user_id,
            f"Session renewal refused: {refusal.code}",
            level="error" if reuse else "warning",
            resource_id=session_id,
            client_ip=client_ip,
        )
        if reuse:
            await _tell_the_owner_once(db, store, session_id)
        return _refused(refusal.code)
    except (BaseDomainError, HTTPException):
        raise
    except Exception as exc:
        raise _unavailable(exc) from exc

    # The rotation is done: from here nothing may turn this into a failure, or
    # the browser would be left without the token the server has just issued.
    csrf_token = set_session_cookies(
        response,
        session_id=session_id,
        access_token=issue_access_token(
            user_id=user_id, session_id=session_id, credential_version=issued.record["cred_v"]
        ),
        access_ttl_seconds=access_ttl_seconds(),
        refresh_token=issued.refresh_token,
        absolute_expires_at=issued.record["absolute_expires_at"],
        now=now,
    )
    await _audit(controller, "token_refresh", user_id, "Session renewed", resource_id=session_id, client_ip=client_ip)
    return _state(issued.record, session_id, now, csrf_token=csrf_token)


@router.post("/logout", dependencies=[Depends(require_renewable_sessions)])
@handle_exceptions
async def logout(
    request: Request,
    db=Depends(get_db),
    controller: AuthController = Depends(get_auth_controller),
):
    """End this browser's session. Works with an expired access token, and is safe to repeat."""
    try:
        user_id = await session_service(db).revoke_by_token(request.cookies.get(refresh_cookie_name()), "logout")
    except Exception as exc:
        # This browser is signed out either way. Say plainly that the server
        # side could not be confirmed instead of reporting a clean sign-out;
        # the session then ends at its idle limit at the latest.
        logger.error("Sign-out could not reach the session store: %s", exc)
        response = JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "Signed out on this browser. The server could not confirm it; please try again"},
        )
        clear_session_cookies(response, legacy_name=settings.AUTH_COOKIE_NAME)
        return response
    response = JSONResponse(content={"message": "Logged out successfully"})
    clear_session_cookies(response, legacy_name=settings.AUTH_COOKIE_NAME)
    if user_id:
        await _audit(controller, "logout", user_id, "User logged out", client_ip=_client_ip(request))
    return response


@router.get("/session", response_model=SessionLoginResponse, dependencies=[Depends(require_renewable_sessions)])
@handle_exceptions
async def current_session(
    request: Request,
    db=Depends(get_db),
    controller: AuthController = Depends(get_auth_controller),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Who is signed in, and how long this session has left."""
    session_id = _current_session_id(request)
    record = await session_service(db).get_active(session_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate credentials")
    return SessionLoginResponse(
        user=await controller.get_current_user_info(current_user),
        session=_state(record, session_id, utc_now()),
    )


@router.get("/csrf", dependencies=[Depends(require_renewable_sessions)])
@handle_exceptions
async def csrf_token(
    request: Request,
    response: Response,
    db=Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Issue this session's CSRF token again, for a page that has lost it."""
    session_id = _current_session_id(request)
    record = await session_service(db).get_active(session_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate credentials")
    remaining = max(1, int((record["absolute_expires_at"] - utc_now()).total_seconds()))
    return {"csrf_token": set_session_csrf_cookie(response, session_id, remaining)}


@router.get("/sessions", response_model=List[SessionSummary], dependencies=[Depends(require_renewable_sessions)])
@handle_exceptions
async def list_sessions(
    request: Request,
    db=Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """The signed-in person's own sessions, newest first."""
    current = _current_session_id(request)
    return [
        SessionSummary(current=view["session_id"] == current, **view)
        for view in await session_service(db).list_for_user(current_user.id)
    ]


@router.post("/logout-others", dependencies=[Depends(require_renewable_sessions)])
@handle_exceptions
async def logout_other_sessions(
    request: Request,
    db=Depends(get_db),
    controller: AuthController = Depends(get_auth_controller),
    current_user: CurrentUser = Depends(get_current_user),
):
    """End every session of the signed-in person except this one."""
    current = _current_session_id(request)
    ended = await session_service(db).revoke_user_sessions(
        current_user.id, "logout_others", revoked_by=current_user.id, keep_session_id=current
    )
    await _audit(controller, "sessions_ended", current_user.id, f"Ended {ended} other session(s)", resource_id=current)
    return {"ended": ended}


@router.delete("/sessions/{session_id}", dependencies=[Depends(require_renewable_sessions)])
@handle_exceptions
async def end_session(
    session_id: str,
    request: Request,
    db=Depends(get_db),
    controller: AuthController = Depends(get_auth_controller),
    current_user: CurrentUser = Depends(get_current_user),
):
    """End one of the signed-in person's own sessions."""
    _current_session_id(request)
    store = session_service(db)
    owner = await store.owner_of(session_id)
    # Someone else's session answers exactly as one that does not exist.
    if owner is None or owner["user_id"] != str(current_user.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    ended = await store.revoke(session_id, "ended_by_user", revoked_by=current_user.id)
    if ended:
        await _audit(controller, "session_ended", current_user.id, "Session ended by its owner", resource_id=session_id)
    return {"ended": ended}
