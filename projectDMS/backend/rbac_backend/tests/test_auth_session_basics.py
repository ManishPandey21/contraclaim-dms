"""Session basics: configurable token lifetime, uncached auth responses, lean claims.

Three properties of the sign-in surface, each pinned by behaviour:

1. **Lifetime comes from configuration.** Login, refresh and SSO read one
   setting, ``AUTH_ACCESS_TOKEN_TTL_SECONDS``; the token's ``exp - iat``, the
   ``expires_in`` field and the session TTL all follow it. Production refuses a
   value outside its bounds, so a typo can neither disable expiry nor stretch it.
2. **Authentication responses are never cached.** Every response from an
   authentication route carries ``Cache-Control: no-store``, error responses
   included.
3. **The token names an identity, not an entitlement.** Authority is read from
   the entitlement store on every request (``core/security.py``); a role list
   in the token would be a stale copy nothing may trust, so none is minted.
"""

from __future__ import annotations

from types import SimpleNamespace

import jwt
import pytest
from fastapi.testclient import TestClient

from rbac_backend.core.config import Settings, settings
from rbac_backend.core.security import CurrentUser, create_access_token
from rbac_backend.routers.auth import AuthController

SESSION_ID = "session-basics"
USER_ID = "user-basics"
EMAIL = "basics@example.com"


class _Audit:
    async def log_token_refreshed(self, *args, **kwargs):
        return True

    async def log_token_refresh_failed(self, *args, **kwargs):
        return True

    async def log_login_successful(self, *args, **kwargs):
        return True

    async def log_login_failed(self, *args, **kwargs):
        return True


class _NoLimit:
    async def check_user_limit(self, *args, **kwargs):
        return True

    async def check_ip_limit(self, *args, **kwargs):
        return None

    async def check_email_limit(self, *args, **kwargs):
        return None


class _Sessions:
    def __init__(self):
        self.created: list = []
        self.extended: list = []

    async def authenticate_user_secure(self, email, password):
        return _user()

    async def is_account_locked(self, user_id):
        return False

    async def reset_failed_attempts(self, user_id):
        return None

    async def create_user_session(self, user_id, client_ip, user_agent, expires_delta):
        self.created.append(expires_delta)
        return SESSION_ID

    async def is_session_active(self, session_id):
        return session_id == SESSION_ID

    async def extend_session(self, session_id, expires_delta):
        self.extended.append(expires_delta)


class _Users:
    async def get_user_by_id(self, user_id):
        return _user()

    async def update_last_login(self, user_id):
        return None


def _user():
    return SimpleNamespace(
        id=USER_ID,
        email=EMAIL,
        username="basics",
        roles=["orguser"],
        disabled=False,
        credential_version=1,
    )


def _current_user() -> CurrentUser:
    return CurrentUser(
        id=USER_ID,
        username="basics",
        email=EMAIL,
        roles=["orguser"],
        organization_id="org-A",
        credential_version=1,
    )


def _controller(sessions: _Sessions) -> AuthController:
    controller = AuthController(sessions, _Users(), SimpleNamespace(), _NoLimit(), _Audit())

    async def _profile(user):
        return {
            "id": USER_ID,
            "username": "basics",
            "email": EMAIL,
            "first_name": "Basics",
            "last_name": "User",
            "roles": ["orguser"],
            "organization_id": "org-A",
            "organizations": ["org-A"],
            "projects": [],
            "permissions": [],
            "is_active": True,
            "is_verified": True,
            "preferences": {"emailNotifications": True, "sharingAlerts": True},
            "created_at": "2026-01-01T00:00:00",
            "last_login": None,
        }

    controller._build_user_response = _profile
    return controller


def _claims(token: str) -> dict:
    return jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])


def _session_token() -> str:
    return create_access_token(
        {"sub": EMAIL, "user_id": USER_ID, "session_id": SESSION_ID, "cred_v": 1}
    )


# --- 1. Lifetime comes from configuration -----------------------------------


@pytest.mark.parametrize("ttl", [600, 1800])
async def test_refresh_issues_a_token_that_lives_for_the_configured_time(monkeypatch, ttl):
    monkeypatch.setattr(settings, "AUTH_ACCESS_TOKEN_TTL_SECONDS", ttl)
    sessions = _Sessions()

    result = await _controller(sessions).refresh_token(_current_user(), _session_token())

    claims = _claims(result.access_token)
    assert claims["exp"] - claims["iat"] == ttl
    assert result.expires_in == ttl
    assert [int(delta.total_seconds()) for delta in sessions.extended] == [ttl]


@pytest.mark.parametrize("ttl", [600, 1800])
async def test_login_issues_a_token_that_lives_for_the_configured_time(monkeypatch, ttl):
    monkeypatch.setattr(settings, "AUTH_ACCESS_TOKEN_TTL_SECONDS", ttl)
    sessions = _Sessions()
    login = SimpleNamespace(email=EMAIL, password="Correct-Horse-9!")

    result = await _controller(sessions).login_user(login, "203.0.113.9", "pytest")

    claims = _claims(result.access_token)
    assert claims["exp"] - claims["iat"] == ttl
    assert result.expires_in == ttl
    assert [int(delta.total_seconds()) for delta in sessions.created] == [ttl]


def test_the_default_lifetime_is_unchanged_at_sixty_minutes():
    assert Settings.model_fields["AUTH_ACCESS_TOKEN_TTL_SECONDS"].default == 3600


def _production_settings(**overrides):
    values = dict(
        ENVIRONMENT="production",
        DATABASE_URL="mongodb://mongo1:27017,mongo2:27017/contraclaim?replicaSet=rs0",
        SECRET_KEY="x" * 32,
        AWS_ACCESS_KEY_ID="aws-key",
        AWS_SECRET_ACCESS_KEY="aws-secret",
        AWS_BUCKET_NAME="bucket",
        OPENAI_API_KEY="openai-key",
        SMTP_USERNAME="smtp-user",
        SMTP_PASSWORD="smtp-password",
        CORS_ORIGINS='["https://app.contraclaim.com"]',
        LANGGRAPH_ENABLED=False,
        APP_REDIS_URL="redis://redis:6379/1",
        METRICS_TOKEN="metrics-token",
        RBAC_ENTITLEMENT_FAIL_OPEN=False,
        AUTH_COOKIE_SECURE=True,
        BACKUP_S3_BUCKET="backup-bucket",
        ANTIVIRUS_ENABLED=True,
        CLAMAV_FAIL_OPEN=False,
    )
    values.update(overrides)
    return values


def _production_errors(**overrides) -> str:
    try:
        Settings(**_production_settings(**overrides)).validate_runtime_configuration()
    except Exception as exc:  # noqa: BLE001 - the gate's own error type is not the subject
        return str(exc)
    return ""


def test_the_production_baseline_used_here_passes_the_gate():
    assert "AUTH_ACCESS_TOKEN_TTL_SECONDS" not in _production_errors()


@pytest.mark.parametrize("ttl", [0, -1, 59, 3601, 86400])
def test_production_refuses_a_lifetime_outside_its_bounds(ttl):
    assert "AUTH_ACCESS_TOKEN_TTL_SECONDS" in _production_errors(AUTH_ACCESS_TOKEN_TTL_SECONDS=ttl)


@pytest.mark.parametrize("ttl", [60, 600, 3600])
def test_production_accepts_a_lifetime_inside_its_bounds(ttl):
    assert "AUTH_ACCESS_TOKEN_TTL_SECONDS" not in _production_errors(
        AUTH_ACCESS_TOKEN_TTL_SECONDS=ttl
    )


# --- 2. Authentication responses are never cached ----------------------------


def test_an_authentication_response_is_marked_no_store():
    from rbac_backend.main import app

    response = TestClient(app).get("/api/csrf-token")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"


def test_a_refused_authentication_request_is_marked_no_store_too():
    from rbac_backend.main import app

    client = TestClient(app)
    client.cookies.set(settings.AUTH_COOKIE_NAME, "not-a-token")
    # Cookie present, no CSRF header: refused by the middleware before any route.
    response = client.post("/api/refresh")

    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "path",
    [
        "/api/login",
        "/api/token",
        "/api/refresh",
        "/api/logout",
        "/api/csrf-token",
        "/api/me",
        "/api/step-up",
        "/api/auth/sso/login",
        "/api/auth/sso/callback",
        "/api/login/",
    ],
)
def test_every_authentication_route_is_covered(path):
    from rbac_backend.core.auth_headers import is_authentication_path

    assert is_authentication_path(path)


@pytest.mark.parametrize(
    "path", ["/api/documents", "/api/letters/abc", "/health", "/api/mentions", "/api/loginx", "/"]
)
def test_other_routes_keep_their_own_caching(path):
    from rbac_backend.core.auth_headers import is_authentication_path

    assert not is_authentication_path(path)


# --- 3. The token names an identity, not an entitlement ----------------------


async def test_a_refreshed_token_carries_no_role_list():
    result = await _controller(_Sessions()).refresh_token(_current_user(), _session_token())

    assert "roles" not in _claims(result.access_token)


async def test_a_login_token_carries_no_role_list():
    login = SimpleNamespace(email=EMAIL, password="Correct-Horse-9!")

    result = await _controller(_Sessions()).login_user(login, "203.0.113.9", "pytest")

    claims = _claims(result.access_token)
    assert "roles" not in claims
    assert claims["user_id"] == USER_ID
    assert claims["session_id"] == SESSION_ID
