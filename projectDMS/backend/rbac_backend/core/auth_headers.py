"""Response headers every authentication route must carry.

Sign-in, refresh, sign-out and the profile call answer with session cookies or
with account data. None of those responses may be kept by a browser cache or an
intermediary, so they are marked ``no-store`` in one place - the request
middleware - instead of route by route, which is how one gets forgotten.
"""

from __future__ import annotations

from typing import MutableMapping

_EXACT_PATHS = frozenset(
    {
        "/api/login",
        "/api/token",
        "/api/refresh",
        "/api/logout",
        "/api/csrf-token",
        "/api/me",
        "/api/step-up",
    }
)
_PREFIXES = ("/api/auth/",)


def is_authentication_path(path: str) -> bool:
    """Whether ``path`` is served by an authentication route."""
    normalized = (path or "").rstrip("/") or "/"
    if normalized in _EXACT_PATHS:
        return True
    return any((normalized + "/").startswith(prefix) for prefix in _PREFIXES)


def apply_no_store(path: str, headers: MutableMapping[str, str]) -> None:
    """Mark an authentication response as never cacheable."""
    if is_authentication_path(path):
        headers["Cache-Control"] = "no-store"
        headers["Pragma"] = "no-cache"
