"""CSRF helpers for cookie-authenticated browser requests."""

from __future__ import annotations

import hmac
import secrets
from hashlib import sha256
from typing import Iterable
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response, status

from .config import settings

CSRF_COOKIE_NAME = "cc_csrf_token"
CSRF_HEADER_NAME = "x-csrf-token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
EXEMPT_PATHS = {
    "/api/login",
    "/api/contact",
    # Logout must not depend on a valid CSRF token: CSRF on logout is low risk
    # (worst case it just signs the user out), and gating it means a stale/missing
    # CSRF cookie leaves the user unable to log out. It only ever clears cookies.
    "/api/logout",
    # Signing in creates the session a CSRF token belongs to; there is none yet.
    "/api/auth/login",
}


def _sign(value: str) -> str:
    key = str(settings.SECRET_KEY or "").encode("utf-8")
    return hmac.new(key, value.encode("utf-8"), sha256).hexdigest()


def create_csrf_token() -> str:
    nonce = secrets.token_urlsafe(32)
    return f"{nonce}.{_sign(nonce)}"


def validate_csrf_token(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    nonce, signature = token.rsplit(".", 1)
    if not nonce or not signature:
        return False
    return hmac.compare_digest(signature, _sign(nonce))


def set_csrf_cookie(response: Response, token: str | None = None, max_age: int | None = None) -> str:
    value = token or create_csrf_token()
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=value,
        max_age=max_age,
        httponly=False,
        secure=bool(settings.AUTH_COOKIE_SECURE),
        samesite=str(settings.AUTH_COOKIE_SAMESITE or "lax").lower(),
        domain=settings.AUTH_COOKIE_DOMAIN,
        path="/",
    )
    return value


def clear_csrf_cookie(response: Response) -> None:
    response.delete_cookie(
        key=CSRF_COOKIE_NAME,
        domain=settings.AUTH_COOKIE_DOMAIN,
        path="/",
    )
    # Also clear a host-only cookie set before AUTH_COOKIE_DOMAIN was configured.
    if settings.AUTH_COOKIE_DOMAIN:
        response.delete_cookie(key=CSRF_COOKIE_NAME, path="/")


def _normalized_origins(origins: Iterable[str]) -> set[str]:
    normalized: set[str] = set()
    for origin in origins or []:
        text = str(origin or "").strip().rstrip("/")
        if text:
            normalized.add(text)
    return normalized


def _same_origin(request: Request, origin: str) -> bool:
    parsed = urlparse(origin)
    if not parsed.scheme or not parsed.netloc:
        return False
    host = request.headers.get("host", "")
    return parsed.netloc.lower() == host.lower() and parsed.scheme.lower() == request.url.scheme.lower()


def origin_is_trusted(origin: str | None, *, host: str, scheme: str) -> bool:
    """Whether ``origin`` is this application: a configured origin, or the host being asked."""
    if not origin:
        return False
    normalized = origin.rstrip("/")
    if normalized in _normalized_origins(settings.CORS_ORIGINS):
        return True
    parsed = urlparse(normalized)
    if not parsed.scheme or not parsed.netloc:
        return False
    return parsed.netloc.lower() == host.lower() and parsed.scheme.lower() == scheme.lower()


# --- Renewable sessions -----------------------------------------------------
#
# The CSRF token of a renewable session is bound to that session: it is a
# random value signed together with the session id, under its own key. A token
# obtained for one session (an attacker's own, say) is refused for any other,
# so being able to plant a cookie in the browser is no longer enough. The
# double-submit comparison stays, and over HTTPS the cookie carries the
# ``__Host-`` prefix, which the browser will not let another host overwrite.


def session_csrf_cookie_name() -> str:
    return "__Host-cc_csrf" if settings.AUTH_COOKIE_SECURE else "cc_csrf"


def _sign_for_session(session_id: str, nonce: str) -> str:
    from .session_tokens import csrf_key

    message = f"{len(session_id)}:{session_id}:{nonce}".encode("utf-8")
    return hmac.new(csrf_key(), message, sha256).hexdigest()


def create_session_csrf_token(session_id: str) -> str:
    nonce = secrets.token_urlsafe(32)
    return f"{nonce}.{_sign_for_session(session_id, nonce)}"


def validate_session_csrf_token(token: str | None, session_id: str | None) -> bool:
    if not token or not session_id or "." not in token or len(token) > 512:
        return False
    nonce, signature = token.rsplit(".", 1)
    if not nonce or not signature:
        return False
    return hmac.compare_digest(signature, _sign_for_session(session_id, nonce))


def set_session_csrf_cookie(response: Response, session_id: str, max_age: int) -> str:
    value = create_session_csrf_token(session_id)
    response.set_cookie(
        key=session_csrf_cookie_name(),
        value=value,
        max_age=max_age,
        httponly=False,
        secure=bool(settings.AUTH_COOKIE_SECURE),
        samesite="lax",
        path="/",
    )
    return value


def clear_session_csrf_cookie(response: Response) -> None:
    response.delete_cookie(
        key=session_csrf_cookie_name(), path="/", secure=bool(settings.AUTH_COOKIE_SECURE), samesite="lax"
    )


def session_id_from_cookies(cookies, path: str) -> str | None:
    """The session the browser's cookies name, for binding the CSRF token.

    The access cookie when we signed it (expired or not); otherwise, on the
    authentication routes, the refresh cookie, which is all the browser holds
    when it renews an expired session.
    """
    from ..services.session_service import SessionService
    from .session_cookies import REFRESH_COOKIE_PATH, access_cookie_name, refresh_cookie_name
    from .session_tokens import session_id_named_by

    session_id = session_id_named_by(cookies.get(access_cookie_name()))
    if session_id:
        return session_id
    if path == REFRESH_COOKIE_PATH or path.startswith(REFRESH_COOKIE_PATH + "/"):
        return SessionService.session_id_of(cookies.get(refresh_cookie_name()))
    return None


SIGN_IN_PATH = "/api/auth/login"


def _require_trusted_source(request: Request) -> None:
    """Refuse an unsafe request that did not come from this application's own pages.

    Browsers state where a request comes from: ``Sec-Fetch-Site``, ``Origin``,
    and failing that ``Referer``. A request that states none of them is not
    from a current browser and is refused here too, since these routes act on
    cookies alone.
    """
    refused = HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid request origin")
    if (request.headers.get("sec-fetch-site") or "").lower() == "cross-site":
        raise refused
    host, scheme = request.headers.get("host", ""), request.url.scheme
    origin = request.headers.get("origin")
    if origin:
        if not origin_is_trusted(origin, host=host, scheme=scheme):
            raise refused
        return
    referer = urlparse(request.headers.get("referer") or "")
    if not referer.scheme or not referer.netloc:
        raise refused
    if not origin_is_trusted(f"{referer.scheme}://{referer.netloc}", host=host, scheme=scheme):
        raise refused


def _validate_renewable_session_request(request: Request, path: str) -> None:
    from .session_cookies import access_cookie_name, refresh_cookie_name

    holds_session = bool(
        request.cookies.get(access_cookie_name()) or request.cookies.get(refresh_cookie_name())
    )
    # Signing in has no session to bind a token to; where the request comes
    # from is what protects it (nobody else's page may sign this browser in).
    if path == SIGN_IN_PATH or holds_session:
        _require_trusted_source(request)
    if path in EXEMPT_PATHS or not holds_session:
        return

    cookie_token = request.cookies.get(session_csrf_cookie_name())
    header_token = request.headers.get(CSRF_HEADER_NAME)
    if not cookie_token or not header_token:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing CSRF token")
    session_id = session_id_from_cookies(request.cookies, path)
    if not hmac.compare_digest(cookie_token, header_token) or not validate_session_csrf_token(
        cookie_token, session_id
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid CSRF token")


def validate_unsafe_cookie_request(request: Request) -> None:
    """Reject unsafe cookie-authenticated browser requests without a valid CSRF token."""

    if request.method.upper() in SAFE_METHODS:
        return

    path = request.url.path.rstrip("/") or "/"
    if settings.AUTH_REFRESH_SESSIONS_ENABLED:
        _validate_renewable_session_request(request, path)
        return
    if path in EXEMPT_PATHS:
        return

    if not request.cookies.get(settings.AUTH_COOKIE_NAME):
        return

    origin = request.headers.get("origin")
    if origin:
        allowed = _normalized_origins(settings.CORS_ORIGINS)
        normalized_origin = origin.rstrip("/")
        if normalized_origin not in allowed and not _same_origin(request, normalized_origin):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid request origin",
            )

    cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
    header_token = request.headers.get(CSRF_HEADER_NAME)
    if not cookie_token or not header_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing CSRF token",
        )
    if not hmac.compare_digest(cookie_token, header_token) or not validate_csrf_token(cookie_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid CSRF token",
        )
