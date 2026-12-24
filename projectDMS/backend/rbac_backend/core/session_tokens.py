"""Access tokens of a renewable session: one strict profile, issued and checked here.

An access token is a short-lived signed statement that names a user and a
session and nothing else. Authority is never read from it; the principal is
rebuilt from the user record on every request (``core/security.py``).

The profile, enforced on the way out and on the way in:

* header: ``alg`` HS256, ``typ`` ``at+jwt``, ``kid`` naming a configured key
* claims: ``iss``, ``aud``, ``sub`` (the immutable user id), ``sid`` (the
  session), ``jti``, ``iat``, ``exp``, and the credential generation

A token missing any of these, signed with an unknown key, or of another type
does not verify. The signing keys are their own secrets: nothing else the
application signs can be replayed as an access token, and the reverse.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any, Dict, Optional

import jwt

from ..services.credential_fields import CREDENTIAL_VERSION_CLAIM
from .config import settings

ALGORITHM = "HS256"
TOKEN_TYPE = "at+jwt"
REQUIRED_CLAIMS = ("iss", "aud", "sub", "sid", "jti", "iat", "exp", CREDENTIAL_VERSION_CLAIM)
#: Tolerance for a clock that runs slightly ahead on the issuing process.
ISSUED_AT_LEEWAY_SECONDS = 5
_DEVELOPMENT_KID = "dev"


class InvalidAccessToken(Exception):
    """The token is not an access token this deployment issued and still honours."""


def _derived(purpose: str) -> str:
    """A purpose-bound secret for deployments that configure none (never production)."""
    return hmac.new(
        str(settings.SECRET_KEY or "").encode("utf-8"), purpose.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def signing_keys() -> Dict[str, str]:
    keys = settings.auth_signing_keys()
    if keys:
        return keys
    # Production refuses to start without configured keys when renewable
    # sessions are on (Settings.renewable_session_configuration_errors).
    return {_DEVELOPMENT_KID: _derived("contraclaim/access-token-signing")}


def active_key() -> tuple[str, str]:
    keys = signing_keys()
    kid = str(settings.AUTH_SIGNING_ACTIVE_KID or "") or next(iter(keys))
    if kid not in keys:
        raise RuntimeError("AUTH_SIGNING_ACTIVE_KID does not name a configured signing key")
    return kid, keys[kid]


def refresh_digest_key() -> bytes:
    configured = str(settings.AUTH_REFRESH_DIGEST_KEY or "")
    return (configured or _derived("contraclaim/refresh-token-digest")).encode("utf-8")


def csrf_key() -> bytes:
    configured = str(settings.AUTH_CSRF_KEY or "")
    return (configured or _derived("contraclaim/session-csrf")).encode("utf-8")


def session_id_named_by(token: Any) -> Optional[str]:
    """The session an access token names, expired or not; ``None`` unless we signed it.

    For deciding which session a CSRF token must belong to, never for
    authenticating: the signature and profile are checked, the lifetime is not.
    """
    if not isinstance(token, str) or not token or len(token) > 4096:
        return None
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != ALGORITHM or header.get("typ") != TOKEN_TYPE:
            return None
        secret = signing_keys().get(header.get("kid") or "")
        if not secret:
            return None
        claims = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            issuer=settings.AUTH_TOKEN_ISSUER,
            audience=settings.AUTH_TOKEN_AUDIENCE,
            options={"require": ["sid"], "verify_exp": False, "verify_iat": False},
        )
    except jwt.PyJWTError:
        return None
    session_id = claims.get("sid")
    return session_id if isinstance(session_id, str) and session_id else None


def access_ttl_seconds() -> int:
    return max(1, int(settings.AUTH_SESSION_ACCESS_TTL_SECONDS))


def issue_access_token(
    *,
    user_id: str,
    session_id: str,
    credential_version: int,
    now: Optional[float] = None,
) -> str:
    issued_at = int(now if now is not None else time.time())
    kid, secret = active_key()
    claims = {
        "iss": settings.AUTH_TOKEN_ISSUER,
        "aud": settings.AUTH_TOKEN_AUDIENCE,
        "sub": str(user_id),
        "sid": str(session_id),
        "jti": secrets.token_urlsafe(16),
        "iat": issued_at,
        "exp": issued_at + access_ttl_seconds(),
        CREDENTIAL_VERSION_CLAIM: int(credential_version),
    }
    return jwt.encode(claims, secret, algorithm=ALGORITHM, headers={"typ": TOKEN_TYPE, "kid": kid})


def decode_access_token(token: Any) -> Dict[str, Any]:
    """The verified claims of ``token``, or ``InvalidAccessToken``."""
    if not isinstance(token, str) or not token or len(token) > 4096:
        raise InvalidAccessToken("not a token")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise InvalidAccessToken("unreadable header") from exc
    if header.get("alg") != ALGORITHM or header.get("typ") != TOKEN_TYPE:
        raise InvalidAccessToken("not an access token")
    kid = header.get("kid")
    secret = signing_keys().get(kid) if isinstance(kid, str) else None
    if not secret:
        raise InvalidAccessToken("unknown signing key")
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            issuer=settings.AUTH_TOKEN_ISSUER,
            audience=settings.AUTH_TOKEN_AUDIENCE,
            leeway=0,
            options={"require": list(REQUIRED_CLAIMS), "verify_iat": False},
        )
    except jwt.PyJWTError as exc:
        raise InvalidAccessToken(type(exc).__name__) from exc

    issued_at = claims.get("iat")
    if isinstance(issued_at, bool) or not isinstance(issued_at, int):
        raise InvalidAccessToken("iat is not a whole number")
    if issued_at > time.time() + ISSUED_AT_LEEWAY_SECONDS:
        raise InvalidAccessToken("issued in the future")
    if claims["exp"] - issued_at > access_ttl_seconds():
        # A lifetime longer than this deployment grants was not minted by it.
        raise InvalidAccessToken("lifetime exceeds the configured maximum")
    if issued_at < int(settings.AUTH_SESSIONS_NOT_BEFORE or 0):
        raise InvalidAccessToken("issued before the sign-in cut-off")
    for name in ("sub", "sid", "jti"):
        if not isinstance(claims.get(name), str) or not claims[name]:
            raise InvalidAccessToken(f"{name} is not a non-empty string")
    version = claims.get(CREDENTIAL_VERSION_CLAIM)
    if isinstance(version, bool) or not isinstance(version, int):
        raise InvalidAccessToken("credential generation is not a whole number")
    return claims


def session_service(db: Any):
    """The durable session store, configured for this deployment."""
    from ..services.session_service import SessionService

    return SessionService(
        db,
        digest_key=refresh_digest_key(),
        retry_window_seconds=int(settings.AUTH_REFRESH_RETRY_WINDOW_SECONDS),
    )


async def end_user_sessions(
    db: Any,
    user_id: str,
    reason: str,
    *,
    revoked_by: Optional[str] = None,
    keep_session_id: Optional[str] = None,
) -> int:
    """End a user's renewable sessions; 0 while that scheme is switched off."""
    if not settings.AUTH_REFRESH_SESSIONS_ENABLED:
        return 0
    return await session_service(db).revoke_user_sessions(
        str(user_id), reason, revoked_by=revoked_by, keep_session_id=keep_session_id
    )
