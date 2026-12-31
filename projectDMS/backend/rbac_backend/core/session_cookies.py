"""Cookies of a renewable session.

Three cookies, all host-only (no ``Domain``), ``SameSite=Lax``:

* the access token, ``HttpOnly``, sent to every path;
* the refresh token, ``HttpOnly``, sent only to the authentication routes, so
  ordinary API traffic never carries it;
* the CSRF token, readable by the page and bound to the session (``core/csrf.py``).

Over HTTPS the names carry the ``__Host-`` / ``__Secure-`` prefixes, which make
the browser itself refuse a copy set without ``Secure``, with a ``Domain``, or
(for ``__Host-``) on a narrower path. A plain-HTTP development server cannot
set prefixed cookies at all, so it uses the bare names.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import Response

from .config import settings
from .csrf import clear_csrf_cookie, clear_session_csrf_cookie, set_session_csrf_cookie

REFRESH_COOKIE_PATH = "/api/auth"


def _secure() -> bool:
    return bool(settings.AUTH_COOKIE_SECURE)


def access_cookie_name() -> str:
    return "__Host-cc_access" if _secure() else "cc_access"


def refresh_cookie_name() -> str:
    return "__Secure-cc_refresh" if _secure() else "cc_refresh"


def _seconds_until(moment: datetime, now: datetime) -> int:
    return max(1, int((moment - now).total_seconds()))


def set_session_cookies(
    response: Response,
    *,
    session_id: str,
    access_token: str,
    access_ttl_seconds: int,
    refresh_token: str,
    absolute_expires_at: datetime,
    now: datetime,
) -> str:
    """Set the three cookies and return the CSRF value. None outlives the session's absolute limit."""
    session_seconds = _seconds_until(absolute_expires_at, now)
    common = dict(httponly=True, secure=_secure(), samesite="lax")
    response.set_cookie(
        key=access_cookie_name(),
        value=access_token,
        max_age=min(int(access_ttl_seconds), session_seconds),
        path="/",
        **common,
    )
    response.set_cookie(
        key=refresh_cookie_name(),
        value=refresh_token,
        max_age=session_seconds,
        path=REFRESH_COOKIE_PATH,
        **common,
    )
    return set_session_csrf_cookie(response, session_id, session_seconds)


def clear_session_cookies(response: Response, *, legacy_name: Optional[str] = None) -> None:
    response.delete_cookie(key=access_cookie_name(), path="/", secure=_secure(), httponly=True, samesite="lax")
    response.delete_cookie(
        key=refresh_cookie_name(), path=REFRESH_COOKIE_PATH, secure=_secure(), httponly=True, samesite="lax"
    )
    if legacy_name:
        response.delete_cookie(key=legacy_name, path="/", domain=settings.AUTH_COOKIE_DOMAIN)
        if settings.AUTH_COOKIE_DOMAIN:
            response.delete_cookie(key=legacy_name, path="/")
    clear_session_csrf_cookie(response)
    if legacy_name:
        clear_csrf_cookie(response)
