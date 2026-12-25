"""Renewable sessions through the real application, against a real MongoDB.

The requests go through the application's own middleware (CSRF, no-store) and
routes; the session record lives in a real database, because the guarantees
under test are MongoDB's atomic updates and nothing a double could vouch for.

What it pins, as a browser would observe it:

* signing in returns no token in the body, only ``HttpOnly`` cookies, and the
  refresh cookie is sent to the authentication routes alone;
* renewal needs no access token, needs the CSRF token, and replaces the
  refresh token every time;
* the CSRF token belongs to one session: a token from another session, or a
  cookie and header planted together, is refused, and so is any unsafe
  request that does not come from the application's own pages;
* a refresh token used twice ends the session for everyone holding it;
* renewing is not activity: an untouched tab still reaches its idle limit,
  and nothing extends a session beyond its absolute limit;
* sign-out, a changed password and a disabled account stop the very next
  request, whatever lifetime the access token has left;
* a store that cannot answer is an outage (503), never a sign-out;
* nothing written to the audit trail contains a token.

Opt-in: set ``AUTH_SESSION_MONGODB_URI`` to a disposable replica set. Every
test creates and drops its own database.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx
import pytest
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient

from rbac_backend.core.config import settings
from rbac_backend.core.database import get_db
from rbac_backend.core.security import create_access_token, get_password_hash
from rbac_backend.routers import auth_sessions
from rbac_backend.routers.auth import AuthController, get_auth_controller
from rbac_backend.services.authentication_service import AuthenticationService
from rbac_backend.services.authorization_service import AuthorizationService
from rbac_backend.services.session_service import SESSIONS_COLLECTION
from rbac_backend.services.user_service import UserService
from rbac_backend.utils.rate_limiter import RateLimiter

MONGODB_URI_ENV = "AUTH_SESSION_MONGODB_URI"
pytestmark = pytest.mark.integration

EMAIL = "pat@example.com"
PASSWORD = "correct horse battery staple"
ACCESS_COOKIE = "cc_access"
REFRESH_COOKIE = "cc_refresh"
CSRF_COOKIE = "cc_csrf"
ORIGIN = "http://testserver"


class _Audit:
    """Keeps every audit call so the tests can read what would be stored."""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    async def log_event(self, event_type, user_id, message, **details):
        self.events.append({"event": event_type, "user_id": user_id, "message": message, **details})
        return True

    async def log_login_failed(self, identifier, reason, **details):
        return await self.log_event("login_failed", identifier, reason, **details)

    async def log_user_logged_out(self, user_id, email, **details):
        return await self.log_event("logout", user_id, f"User {email} logged out", **details)

    def of(self, event: str) -> List[Dict[str, Any]]:
        return [entry for entry in self.events if entry["event"] == event]


class _NoPermissions:
    async def get_effective_permission_names(self, user_id: str) -> List[str]:
        return []


class _Harness:
    def __init__(self, db, audit: _Audit, app) -> None:
        self.db = db
        self.audit = audit
        self.app = app
        self.user_id: Optional[ObjectId] = None

    @property
    def sessions(self):
        return self.db[SESSIONS_COLLECTION]

    def browser(self) -> httpx.AsyncClient:
        """A browser on the application's own page: every request states that origin."""
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN, headers={"Origin": ORIGIN}
        )

    async def add_user(self, email: str = EMAIL, **fields: Any) -> ObjectId:
        document = {
            "email": email,
            "username": email.split("@")[0],
            "hashed_password": get_password_hash(PASSWORD),
            "roles": [],
            "account_type": "client_user",
            "disabled": False,
            "credential_version": 1,
            "created_at": datetime.utcnow(),
            **fields,
        }
        result = await self.db.users.insert_one(document)
        return result.inserted_id

    async def sign_in(self, browser: httpx.AsyncClient, email: str = EMAIL) -> httpx.Response:
        response = await browser.post("/api/auth/login", json={"email": email, "password": PASSWORD})
        assert response.status_code == 200, response.text
        return response

    async def session_record(self, browser: httpx.AsyncClient) -> Dict[str, Any]:
        session_id = browser.cookies.get(REFRESH_COOKIE).split(".")[0]
        return await self.sessions.find_one({"_id": session_id})


def _csrf(browser: httpx.AsyncClient) -> Dict[str, str]:
    return {"X-CSRF-Token": browser.cookies.get(CSRF_COOKIE) or ""}


async def _renew(browser: httpx.AsyncClient, **body: Any) -> httpx.Response:
    return await browser.post("/api/auth/refresh", json=body or None, headers=_csrf(browser))


@asynccontextmanager
async def _application(monkeypatch, *, enabled: bool = True) -> AsyncIterator[_Harness]:
    uri = os.getenv(MONGODB_URI_ENV)
    if not uri:
        pytest.skip(f"{MONGODB_URI_ENV} is not set")
    from rbac_backend.main import app

    monkeypatch.setattr(settings, "AUTH_REFRESH_SESSIONS_ENABLED", enabled)
    RateLimiter._shared_buckets.clear()
    RateLimiter._shared_user_requests.clear()

    client = AsyncIOMotorClient(uri)
    name = f"auth_routes_{uuid.uuid4().hex[:12]}"
    db = client[name]
    audit = _Audit()

    async def _db():
        yield db

    async def _controller() -> AuthController:
        authentication = AuthenticationService()
        authentication._db = db
        controller = AuthController(
            authentication, UserService(db), AuthorizationService(), RateLimiter(scope="auth"), audit
        )
        controller.permission_service = _NoPermissions()
        return controller

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_auth_controller] = _controller
    harness = _Harness(db, audit, app)
    try:
        harness.user_id = await harness.add_user()
        yield harness
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_auth_controller, None)
        await client.drop_database(name)


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------
async def test_every_route_answers_404_while_the_switch_is_off(monkeypatch) -> None:
    async with _application(monkeypatch, enabled=False) as harness, harness.browser() as browser:
        assert (await browser.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})).status_code == 404
        assert (await browser.post("/api/auth/refresh")).status_code == 404
        assert (await browser.post("/api/auth/logout")).status_code == 404
        assert (await browser.post("/api/auth/logout-others")).status_code == 404
        assert (await browser.get("/api/auth/session")).status_code == 404
        assert (await browser.get("/api/auth/sessions")).status_code == 404
        assert (await browser.delete("/api/auth/sessions/anything")).status_code == 404
        assert await harness.sessions.count_documents({}) == 0


async def test_the_earlier_sign_in_routes_are_gone_once_the_switch_is_on(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        response = await browser.post("/api/login", json={"email": EMAIL, "password": PASSWORD})
        assert response.status_code == 410
        assert "set-cookie" not in response.headers
        assert (await browser.post("/api/refresh")).status_code == 410


# ---------------------------------------------------------------------------
# Signing in
# ---------------------------------------------------------------------------
async def test_signing_in_returns_cookies_and_no_token_in_the_body(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        response = await harness.sign_in(browser)

        body = response.text
        for name in (ACCESS_COOKIE, REFRESH_COOKIE):
            assert browser.cookies.get(name), f"{name} was not set"
            assert browser.cookies.get(name) not in body
        assert "access_token" not in body and "refresh_token" not in body
        assert response.headers["cache-control"] == "no-store"

        payload = response.json()
        assert payload["user"]["email"] == EMAIL
        assert payload["session"]["tier"] == "standard"
        assert payload["session"]["access_expires_in"] == settings.AUTH_SESSION_ACCESS_TTL_SECONDS
        assert payload["session"]["idle_timeout_seconds"] == settings.AUTH_SESSION_IDLE_SECONDS


async def test_the_cookies_are_httponly_host_only_and_the_refresh_cookie_is_path_restricted(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        response = await harness.sign_in(browser)
        cookies = {line.split("=", 1)[0]: line.lower() for line in response.headers.get_list("set-cookie")}

        for name in (ACCESS_COOKIE, REFRESH_COOKIE):
            assert "httponly" in cookies[name]
            assert "samesite=lax" in cookies[name]
            assert "domain=" not in cookies[name]
        assert "path=/;" in cookies[ACCESS_COOKIE] or cookies[ACCESS_COOKIE].rstrip().endswith("path=/")
        assert "path=/api/auth" in cookies[REFRESH_COOKIE]
        assert "httponly" not in cookies[CSRF_COOKIE]


async def test_over_https_the_cookie_names_carry_the_browser_enforced_prefixes(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_COOKIE_SECURE", True)
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        response = await browser.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
        cookies = {line.split("=", 1)[0]: line.lower() for line in response.headers.get_list("set-cookie")}

        access, refresh = cookies["__Host-cc_access"], cookies["__Secure-cc_refresh"]
        for cookie in (access, refresh):
            assert "secure" in cookie and "httponly" in cookie and "domain=" not in cookie
        assert "path=/api/auth" in refresh
        assert "path=/api/auth" not in access


async def test_the_refresh_cookie_is_not_sent_to_ordinary_api_routes(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        request = browser.build_request("GET", "/api/me")
        browser.cookies.set_cookie_header(request)
        assert REFRESH_COOKIE not in request.headers["cookie"]
        assert ACCESS_COOKIE in request.headers["cookie"]


async def test_a_wrong_password_opens_no_session(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        response = await browser.post("/api/auth/login", json={"email": EMAIL, "password": "wrong"})
        assert response.status_code == 401
        assert "set-cookie" not in response.headers
        assert await harness.sessions.count_documents({}) == 0


async def test_a_disabled_account_cannot_sign_in(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.db.users.update_one({"_id": harness.user_id}, {"$set": {"disabled": True}})
        response = await browser.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
        assert response.status_code == 401
        assert await harness.sessions.count_documents({}) == 0


async def test_super_admins_and_staff_get_the_shorter_limits(monkeypatch) -> None:
    async with _application(monkeypatch) as harness:
        await harness.add_user("root@example.com", roles=["superadmin"])
        await harness.add_user("staff@example.com", account_type="contraclaim_staff")
        for email in ("root@example.com", "staff@example.com"):
            async with harness.browser() as browser:
                session = (await harness.sign_in(browser, email)).json()["session"]
                assert session["tier"] == "privileged"
                assert session["idle_timeout_seconds"] == settings.AUTH_PRIVILEGED_SESSION_IDLE_SECONDS
                record = await harness.session_record(browser)
                lifetime = (record["absolute_expires_at"] - record["created_at"]).total_seconds()
                assert lifetime == settings.AUTH_PRIVILEGED_SESSION_ABSOLUTE_SECONDS


async def test_signing_in_again_in_the_same_browser_ends_the_session_it_replaces(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        first = (await harness.session_record(browser))["_id"]
        await harness.sign_in(browser)
        second = (await harness.session_record(browser))["_id"]

        assert first != second
        assert (await harness.sessions.find_one({"_id": first}))["revoked_reason"] == "superseded"
        assert (await harness.sessions.find_one({"_id": second}))["revoked_at"] is None


# ---------------------------------------------------------------------------
# What authenticates
# ---------------------------------------------------------------------------
async def test_the_access_cookie_authenticates_and_reports_the_session(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        response = await browser.get("/api/auth/session")
        assert response.status_code == 200
        assert response.json()["user"]["email"] == EMAIL
        assert response.json()["session"]["session_id"] == (await harness.session_record(browser))["_id"]


async def test_a_token_of_the_earlier_scheme_does_not_authenticate_as_a_cookie(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        earlier = create_access_token({"sub": EMAIL, "user_id": str(harness.user_id), "cred_v": 1})
        for name in (ACCESS_COOKIE, settings.AUTH_COOKIE_NAME):
            browser.cookies.set(name, earlier)
        assert (await browser.get("/api/me")).status_code == 401
        assert (await browser.get("/api/me")).status_code == 401


async def test_an_access_token_is_refused_as_a_bearer_token(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        token = browser.cookies.get(ACCESS_COOKIE)
        async with harness.browser() as other:
            response = await other.get("/api/me", headers={"Authorization": f"Bearer {token}"})
            assert response.status_code == 401


async def test_bearer_tokens_can_be_switched_off_altogether(monkeypatch) -> None:
    async with _application(monkeypatch, enabled=False) as harness, harness.browser() as browser:
        earlier = create_access_token({"sub": EMAIL, "user_id": str(harness.user_id), "cred_v": 1})
        headers = {"Authorization": f"Bearer {earlier}"}
        assert (await browser.get("/api/me", headers=headers)).status_code == 200
        monkeypatch.setattr(settings, "AUTH_BEARER_TOKENS_ENABLED", False)
        assert (await browser.get("/api/me", headers=headers)).status_code == 401


# ---------------------------------------------------------------------------
# Renewal
# ---------------------------------------------------------------------------
async def test_renewal_needs_no_access_token_and_replaces_both_tokens(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        old_access, old_refresh = browser.cookies.get(ACCESS_COOKIE), browser.cookies.get(REFRESH_COOKIE)
        browser.cookies.delete(ACCESS_COOKIE)  # the access token has expired

        response = await _renew(browser)

        assert response.status_code == 200, response.text
        assert browser.cookies.get(REFRESH_COOKIE) not in (None, old_refresh)
        assert browser.cookies.get(ACCESS_COOKIE) not in (None, old_access)
        assert browser.cookies.get(REFRESH_COOKIE) not in response.text
        assert response.headers["cache-control"] == "no-store"
        assert (await browser.get("/api/auth/session")).status_code == 200


async def test_sign_in_and_renewal_report_the_csrf_value_for_a_page_that_cannot_read_the_cookie(monkeypatch) -> None:
    """A page on another host of the site than the API cannot read the API's cookies."""
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        signed_in = (await harness.sign_in(browser)).json()["session"]["csrf_token"]
        assert signed_in and signed_in == browser.cookies.get(CSRF_COOKIE)

        renewed = await browser.post("/api/auth/refresh", headers={"X-CSRF-Token": signed_in})
        assert renewed.status_code == 200, renewed.text
        assert renewed.json()["csrf_token"] == browser.cookies.get(CSRF_COOKIE)

        # Reading the session reports no value: only issuing one does.
        assert (await browser.get("/api/auth/session")).json()["session"]["csrf_token"] is None


async def test_renewal_without_the_csrf_token_is_refused_even_with_no_access_cookie(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        before = (await harness.session_record(browser))["refresh_digest"]
        browser.cookies.delete(ACCESS_COOKIE)

        assert (await browser.post("/api/auth/refresh")).status_code == 403
        assert (await browser.post("/api/auth/refresh", headers={"X-CSRF-Token": "forged"})).status_code == 403
        assert (await harness.session_record(browser))["refresh_digest"] == before


async def test_a_cross_site_origin_cannot_renew_a_session(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        response = await browser.post(
            "/api/auth/refresh", headers={**_csrf(browser), "Origin": "https://attacker.example"}
        )
        assert response.status_code == 403


async def test_a_csrf_token_from_another_session_is_refused(monkeypatch) -> None:
    async with _application(monkeypatch) as harness:
        await harness.add_user("mallory@example.com")
        async with harness.browser() as victim, harness.browser() as attacker:
            await harness.sign_in(victim)
            await harness.sign_in(attacker, "mallory@example.com")
            planted = attacker.cookies.get(CSRF_COOKIE)  # genuine, but for the attacker's own session
            before = (await harness.session_record(victim))["refresh_digest"]

            # The attacker manages to plant both halves of the double submit.
            victim.cookies.set(CSRF_COOKIE, planted)
            for path in ("/api/auth/refresh", "/api/auth/logout", "/api/auth/logout-others"):
                response = await victim.post(path, headers={"X-CSRF-Token": planted})
                assert response.status_code == 403, path
                assert response.json()["detail"] == "Invalid CSRF token"

            record = await harness.session_record(victim)
            assert record["refresh_digest"] == before and record["revoked_at"] is None


async def test_a_token_of_the_earlier_unbound_kind_is_refused(monkeypatch) -> None:
    from rbac_backend.core.csrf import create_csrf_token

    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        unbound = create_csrf_token()
        browser.cookies.set(CSRF_COOKIE, unbound)
        assert (await browser.post("/api/auth/refresh", headers={"X-CSRF-Token": unbound})).status_code == 403


@pytest.mark.parametrize(
    "source, allowed",
    [
        ({"Origin": ORIGIN}, True),
        ({"Referer": f"{ORIGIN}/letters/4963"}, True),
        ({}, False),
        ({"Origin": "https://attacker.example"}, False),
        ({"Origin": "null"}, False),
        ({"Referer": "https://attacker.example/page"}, False),
        ({"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"}, False),
        ({"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}, True),
    ],
    ids=["origin", "referer-only", "unstated", "foreign-origin", "null-origin", "foreign-referer",
         "cross-site-fetch", "same-origin-fetch"],
)
async def test_unsafe_requests_must_come_from_the_applications_own_pages(monkeypatch, source, allowed) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        cookies = "; ".join(f"{name}={value}" for name, value in browser.cookies.items())
        token = browser.cookies.get(CSRF_COOKIE)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=harness.app), base_url=ORIGIN) as raw:
            # Signing in: no session yet, so the source of the request is the protection.
            signed_in = await raw.post(
                "/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers=source
            )
            assert (signed_in.status_code == 200) is allowed, signed_in.text
            # An ordinary unsafe request with a perfectly good CSRF token.
            ended = await raw.post(
                "/api/auth/logout-others", headers={**source, "Cookie": cookies, "X-CSRF-Token": token}
            )
            assert (ended.status_code == 200) is allowed, ended.text
            # The earlier sign-out route is exempt from the token, not from this.
            out = await raw.post("/api/logout", headers={**source, "Cookie": cookies})
            assert (out.status_code == 200) is allowed, out.text


async def test_a_page_that_lost_its_csrf_token_can_get_it_again(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        browser.cookies.delete(CSRF_COOKIE)
        assert (await browser.post("/api/auth/logout-others")).status_code == 403

        reissued = (await browser.get("/api/auth/csrf")).json()["csrf_token"]
        assert reissued == browser.cookies.get(CSRF_COOKIE)
        assert (await browser.post("/api/auth/logout-others", headers=_csrf(browser))).status_code == 200

        # The route older pages call answers with the same kind of token.
        browser.cookies.delete(CSRF_COOKIE)
        older = (await browser.get("/api/csrf-token")).json()["csrf_token"]
        assert older and older == browser.cookies.get(CSRF_COOKIE)
        assert (await browser.post("/api/auth/logout-others", headers=_csrf(browser))).status_code == 200

        async with harness.browser() as signed_out:
            assert (await signed_out.get("/api/auth/csrf")).status_code == 401
            assert (await signed_out.get("/api/csrf-token")).json()["csrf_token"] == ""


async def test_a_refresh_token_used_twice_ends_the_session_for_every_holder(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_REFRESH_RETRY_WINDOW_SECONDS", 0)
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        stolen = browser.cookies.get(REFRESH_COOKIE)
        assert (await _renew(browser)).status_code == 200  # the rightful browser moves on

        async with harness.browser() as thief:
            thief.cookies.set(REFRESH_COOKIE, stolen, path="/api/auth")
            thief.cookies.set(CSRF_COOKIE, browser.cookies.get(CSRF_COOKIE))
            replay = await _renew(thief)

        assert replay.status_code == 401
        assert replay.json()["code"] == "reuse_detected"
        record = await harness.session_record(browser)
        assert record["revoked_reason"] == "reuse_detected"
        # The rightful browser's newer tokens are dead too, at once.
        assert (await browser.get("/api/me")).status_code == 401
        assert (await _renew(browser)).json()["code"] == "reuse_detected"
        assert harness.audit.of("refresh_token_reuse"), "the reuse was not recorded"


async def test_simultaneous_renewals_of_one_token_yield_exactly_one_successor(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_REFRESH_RETRY_WINDOW_SECONDS", 0)
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        cookies = dict(browser.cookies.items())
        headers = {
            "X-CSRF-Token": cookies[CSRF_COOKIE],
            "Cookie": f"{REFRESH_COOKIE}={cookies[REFRESH_COOKIE]}; {CSRF_COOKIE}={cookies[CSRF_COOKIE]}",
        }

        async def attempt() -> int:
            async with harness.browser() as tab:
                return (await tab.post("/api/auth/refresh", headers=headers)).status_code

        results = await asyncio.gather(*(attempt() for _ in range(8)))
        assert results.count(200) == 1, results
        assert (await harness.session_record(browser))["rotation_count"] == 1


async def test_a_lost_response_can_be_retried_once_within_the_window(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        presented = browser.cookies.get(REFRESH_COOKIE)
        csrf = browser.cookies.get(CSRF_COOKIE)
        headers = {"X-CSRF-Token": csrf, "Cookie": f"{REFRESH_COOKIE}={presented}; {CSRF_COOKIE}={csrf}"}

        async def send() -> httpx.Response:
            async with harness.browser() as tab:  # a tab that never saw the first answer
                return await tab.post("/api/auth/refresh", headers=headers)

        assert (await send()).status_code == 200
        assert (await send()).status_code == 200
        third = await send()
        assert third.status_code == 401 and third.json()["code"] == "reuse_detected"


# ---------------------------------------------------------------------------
# Idle and absolute limits
# ---------------------------------------------------------------------------
async def test_renewing_is_not_activity(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        before = await harness.session_record(browser)

        for _ in range(3):
            assert (await _renew(browser)).status_code == 200

        after = await harness.session_record(browser)
        assert after["idle_expires_at"] == before["idle_expires_at"]
        assert after["last_activity_at"] == before["last_activity_at"]


async def test_reported_activity_moves_the_idle_limit_but_never_past_the_absolute_limit(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        session_id = (await harness.session_record(browser))["_id"]
        # Ten minutes into the session, the person last typed two minutes ago.
        shift = timedelta(minutes=10)
        record = await harness.sessions.find_one({"_id": session_id})
        await harness.sessions.update_one(
            {"_id": session_id},
            {"$set": {key: record[key] - shift for key in (
                "created_at", "last_activity_at", "idle_expires_at", "absolute_expires_at", "rotated_at")}},
        )
        before = await harness.sessions.find_one({"_id": session_id})

        assert (await _renew(browser, idle_seconds=120)).status_code == 200

        after = await harness.sessions.find_one({"_id": session_id})
        moved = (after["idle_expires_at"] - before["idle_expires_at"]).total_seconds()
        assert 470 <= moved <= 490, moved  # ten minutes minus the two reported
        assert after["absolute_expires_at"] == before["absolute_expires_at"]

        # Close to the absolute limit the idle limit is clamped to it.
        near = datetime.utcnow() + timedelta(minutes=5)
        await harness.sessions.update_one({"_id": session_id}, {"$set": {"absolute_expires_at": near}})
        assert (await _renew(browser, idle_seconds=0)).status_code == 200
        clamped = await harness.sessions.find_one({"_id": session_id})
        assert clamped["idle_expires_at"] == clamped["absolute_expires_at"]


async def test_an_idle_session_stops_authenticating_and_cannot_be_renewed(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        session_id = (await harness.session_record(browser))["_id"]
        past = datetime.utcnow() - timedelta(seconds=1)
        await harness.sessions.update_one({"_id": session_id}, {"$set": {"idle_expires_at": past}})

        # The access token itself has minutes left; the session does not.
        assert (await browser.get("/api/me")).status_code == 401
        response = await _renew(browser, idle_seconds=0)  # claiming activity now is too late
        assert response.status_code == 401
        assert response.json()["code"] == "session_idle"
        assert browser.cookies.get(REFRESH_COOKIE) is None and browser.cookies.get(ACCESS_COOKIE) is None


async def test_a_session_past_its_absolute_limit_cannot_be_renewed(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        session_id = (await harness.session_record(browser))["_id"]
        past = datetime.utcnow() - timedelta(seconds=1)
        await harness.sessions.update_one({"_id": session_id}, {"$set": {"absolute_expires_at": past}})

        assert (await browser.get("/api/me")).status_code == 401
        response = await _renew(browser, idle_seconds=0)
        assert response.status_code == 401 and response.json()["code"] == "session_expired"


# ---------------------------------------------------------------------------
# Ending a session
# ---------------------------------------------------------------------------
async def test_signing_out_stops_the_access_token_at_once(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        access, refresh = browser.cookies.get(ACCESS_COOKIE), browser.cookies.get(REFRESH_COOKIE)
        csrf = browser.cookies.get(CSRF_COOKIE)

        response = await browser.post("/api/auth/logout", headers=_csrf(browser))
        assert response.status_code == 200
        assert browser.cookies.get(ACCESS_COOKIE) is None and browser.cookies.get(REFRESH_COOKIE) is None

        # Copies of both tokens kept from before the sign-out are worthless.
        async with harness.browser() as copy:
            copy.cookies.set(ACCESS_COOKIE, access)
            copy.cookies.set(REFRESH_COOKIE, refresh, path="/api/auth")
            copy.cookies.set(CSRF_COOKIE, csrf)
            assert (await copy.get("/api/me")).status_code == 401
            assert (await copy.get("/api/me")).status_code == 401
            assert (await _renew(copy)).json()["code"] == "session_revoked"


async def test_signing_out_works_after_the_access_token_has_expired(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        session_id = (await harness.session_record(browser))["_id"]
        browser.cookies.delete(ACCESS_COOKIE)

        assert (await browser.post("/api/auth/logout", headers=_csrf(browser))).status_code == 200
        assert (await harness.sessions.find_one({"_id": session_id}))["revoked_reason"] == "logout"
        # Repeating it is harmless.
        assert (await browser.post("/api/auth/logout")).status_code == 200


async def test_the_earlier_sign_out_route_ends_the_renewable_session_too(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        session_id = (await harness.session_record(browser))["_id"]
        access = browser.cookies.get(ACCESS_COOKIE)

        assert (await browser.post("/api/logout")).status_code == 200  # a page loaded before the switch
        assert (await harness.sessions.find_one({"_id": session_id}))["revoked_reason"] == "logout"
        assert browser.cookies.get(ACCESS_COOKIE) is None and browser.cookies.get(REFRESH_COOKIE) is None
        async with harness.browser() as copy:
            copy.cookies.set(ACCESS_COOKIE, access)
            assert (await copy.get("/api/me")).status_code == 401


async def test_a_session_id_alone_cannot_sign_someone_else_out(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        session_id = (await harness.session_record(browser))["_id"]
        async with harness.browser() as stranger:
            stranger.cookies.set(REFRESH_COOKIE, f"{session_id}.guessed-secret", path="/api/auth")
            stranger.cookies.set(CSRF_COOKIE, browser.cookies.get(CSRF_COOKIE))
            assert (await stranger.post("/api/auth/logout", headers=_csrf(stranger))).status_code == 200
        assert (await harness.sessions.find_one({"_id": session_id}))["revoked_at"] is None
        # Nor does a guessed token end the session through renewal.
        async with harness.browser() as stranger:
            stranger.cookies.set(REFRESH_COOKIE, f"{session_id}.guessed-secret", path="/api/auth")
            stranger.cookies.set(CSRF_COOKIE, browser.cookies.get(CSRF_COOKIE))
            assert (await _renew(stranger)).status_code == 401
        assert (await browser.get("/api/auth/session")).status_code == 200


async def test_a_renewal_racing_a_sign_out_never_leaves_a_live_session(monkeypatch) -> None:
    async with _application(monkeypatch) as harness:
        for _ in range(5):
            async with harness.browser() as browser:
                await harness.sign_in(browser)
                session_id = (await harness.session_record(browser))["_id"]
                cookies = dict(browser.cookies.items())
                headers = {
                    "X-CSRF-Token": cookies[CSRF_COOKIE],
                    "Cookie": "; ".join(f"{name}={value}" for name, value in cookies.items()),
                }

                async def call(path: str) -> httpx.Response:
                    async with harness.browser() as tab:
                        return await tab.post(path, headers=headers)

                renewed, signed_out = await asyncio.gather(call("/api/auth/refresh"), call("/api/auth/logout"))
                assert signed_out.status_code == 200
                assert (await harness.sessions.find_one({"_id": session_id}))["revoked_at"] is not None

                # Whatever the renewal handed out, none of it works now.
                async with harness.browser() as after:
                    for header in renewed.headers.get_list("set-cookie"):
                        name, value = header.split(";", 1)[0].split("=", 1)
                        if value:
                            after.cookies.set(name, value, path="/api/auth" if name == REFRESH_COOKIE else "/")
                    after.cookies.set(CSRF_COOKIE, cookies[CSRF_COOKIE])
                    assert (await after.get("/api/me")).status_code == 401
                    assert (await _renew(after)).status_code == 401


async def test_a_changed_password_ends_the_session_on_the_next_request(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        await harness.db.users.update_one({"_id": harness.user_id}, {"$inc": {"credential_version": 1}})

        assert (await browser.get("/api/me")).status_code == 401
        response = await _renew(browser, idle_seconds=0)
        assert response.status_code == 401 and response.json()["code"] == "credentials_changed"
        assert (await harness.sessions.find_one({"user_id": str(harness.user_id)}))["revoked_at"] is not None


async def test_a_disabled_account_is_stopped_on_the_next_request_and_its_session_ended(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        session_id = (await harness.session_record(browser))["_id"]
        await harness.db.users.update_one({"_id": harness.user_id}, {"$set": {"disabled": True}})

        assert (await browser.get("/api/me")).status_code == 401
        response = await _renew(browser)
        assert response.status_code == 401 and response.json()["code"] == "account_inactive"
        assert (await harness.sessions.find_one({"_id": session_id}))["revoked_reason"] == "account_inactive"


async def test_the_sign_in_cut_off_ends_sessions_opened_before_it(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        monkeypatch.setattr(settings, "AUTH_SESSIONS_NOT_BEFORE", int(time.time()) + 60)

        assert (await browser.get("/api/me")).status_code == 401
        response = await _renew(browser)
        assert response.status_code == 401 and response.json()["code"] == "session_revoked"


# ---------------------------------------------------------------------------
# A person's own sessions
# ---------------------------------------------------------------------------
async def test_a_person_sees_their_own_sessions_and_can_end_the_others(monkeypatch) -> None:
    async with _application(monkeypatch) as harness:
        await harness.add_user("someone-else@example.com")
        async with harness.browser() as laptop, harness.browser() as phone, harness.browser() as outsider:
            await harness.sign_in(laptop)
            await harness.sign_in(phone)
            await harness.sign_in(outsider, "someone-else@example.com")
            outsider_session = (await harness.session_record(outsider))["_id"]

            listed = (await laptop.get("/api/auth/sessions")).json()
            assert len(listed) == 2
            assert [entry["current"] for entry in listed].count(True) == 1
            assert outsider_session not in {entry["session_id"] for entry in listed}
            assert "refresh_digest" not in json.dumps(listed) and "consumed_digests" not in json.dumps(listed)

            # Someone else's session answers as if it did not exist, and survives.
            response = await laptop.delete(f"/api/auth/sessions/{outsider_session}", headers=_csrf(laptop))
            assert response.status_code == 404
            assert (await outsider.get("/api/auth/session")).status_code == 200

            ended = await laptop.post("/api/auth/logout-others", headers=_csrf(laptop))
            assert ended.json() == {"ended": 1}
            assert (await phone.get("/api/me")).status_code == 401
            assert (await laptop.get("/api/auth/session")).status_code == 200
            assert (await outsider.get("/api/auth/session")).status_code == 200


async def test_a_person_can_end_one_of_their_sessions_by_id(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as laptop, harness.browser() as phone:
        await harness.sign_in(laptop)
        await harness.sign_in(phone)
        phone_session = (await harness.session_record(phone))["_id"]

        response = await laptop.delete(f"/api/auth/sessions/{phone_session}", headers=_csrf(laptop))
        assert response.json() == {"ended": True}
        assert (await phone.get("/api/me")).status_code == 401
        assert (await laptop.get("/api/auth/session")).status_code == 200


async def test_after_their_own_password_change_this_browser_stays_and_the_others_are_out(monkeypatch) -> None:
    new_password = "A-new-Passw0rd-for-Pat"
    async with _application(monkeypatch) as harness, harness.browser() as laptop, harness.browser() as phone:
        await harness.sign_in(laptop)
        await harness.sign_in(phone)
        old_access = laptop.cookies.get(ACCESS_COOKIE)

        response = await laptop.post(
            "/api/profiles/change-password",
            json={"current_password": PASSWORD, "new_password": new_password},
            headers=_csrf(laptop),
        )
        assert response.status_code == 200, response.text
        assert response.json()["signed_in"] is True

        # This browser carries on, and can still renew.
        assert (await laptop.get("/api/me")).status_code == 200
        assert (await _renew(laptop)).status_code == 200
        # The other browser is out, and so is a copy of this one's earlier token.
        assert (await phone.get("/api/me")).status_code == 401
        assert (await _renew(phone)).status_code == 401
        async with harness.browser() as copy:
            copy.cookies.set(ACCESS_COOKIE, old_access)
            assert (await copy.get("/api/me")).status_code == 401
        # The old password no longer signs in; the new one does.
        async with harness.browser() as fresh:
            wrong = await fresh.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
            assert wrong.status_code == 401
            right = await fresh.post("/api/auth/login", json={"email": EMAIL, "password": new_password})
            assert right.status_code == 200


def _record_notices(monkeypatch) -> list:
    """Switch security notices on and record them instead of reaching a mail server."""
    from rbac_backend.services import security_email_service

    sent: list = []

    async def _send(db, user_id, event, **_):
        sent.append((str(user_id), event))
        return True

    monkeypatch.setattr(settings, "AUTH_SECURITY_EMAILS_ENABLED", True)
    monkeypatch.setattr(security_email_service, "send_security_email", _send)
    return sent


async def test_the_owner_is_told_once_when_a_session_is_ended_for_reuse(monkeypatch) -> None:
    from rbac_backend.services import security_email_service

    monkeypatch.setattr(settings, "AUTH_REFRESH_RETRY_WINDOW_SECONDS", 0)
    sent = _record_notices(monkeypatch)
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        used = browser.cookies.get(REFRESH_COOKIE)
        assert (await _renew(browser)).status_code == 200
        await security_email_service.wait_for_pending()
        assert sent == []  # an ordinary renewal tells nobody anything

        current = browser.cookies.get(REFRESH_COOKIE)
        browser.cookies.set(REFRESH_COOKIE, used, path="/api/auth")
        assert (await _renew(browser)).json()["code"] == "reuse_detected"
        # Every later attempt on the ended session gets the same answer, and no second email.
        browser.cookies.set(REFRESH_COOKIE, current, path="/api/auth")
        await _renew(browser)
        browser.cookies.set(REFRESH_COOKIE, used, path="/api/auth")
        await _renew(browser)
        await security_email_service.wait_for_pending()

        assert sent == [(str(harness.user_id), security_email_service.SESSION_ENDED_FOR_SECURITY)]


async def test_the_person_is_told_when_their_password_changes(monkeypatch) -> None:
    from rbac_backend.services import security_email_service

    sent = _record_notices(monkeypatch)
    async with _application(monkeypatch) as harness, harness.browser() as laptop:
        await harness.sign_in(laptop)
        refused = await laptop.post(
            "/api/profiles/change-password",
            json={"current_password": "not it", "new_password": "A-new-Passw0rd-for-Pat"},
            headers=_csrf(laptop),
        )
        assert refused.status_code >= 400
        await security_email_service.wait_for_pending()
        assert sent == []  # a change that did not happen is not announced

        changed = await laptop.post(
            "/api/profiles/change-password",
            json={"current_password": PASSWORD, "new_password": "A-new-Passw0rd-for-Pat"},
            headers=_csrf(laptop),
        )
        assert changed.status_code == 200, changed.text
        await security_email_service.wait_for_pending()
        assert sent == [(str(harness.user_id), security_email_service.PASSWORD_CHANGED)]


async def test_a_wrong_current_password_changes_nothing_and_ends_no_session(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as laptop, harness.browser() as phone:
        await harness.sign_in(laptop)
        await harness.sign_in(phone)
        response = await laptop.post(
            "/api/profiles/change-password",
            json={"current_password": "not it", "new_password": "A-new-Passw0rd-for-Pat"},
            headers=_csrf(laptop),
        )
        assert response.status_code >= 400
        assert (await laptop.get("/api/me")).status_code == 200
        assert (await phone.get("/api/me")).status_code == 200


async def test_an_administrator_can_end_all_of_a_users_sessions(monkeypatch) -> None:
    from rbac_backend.core.session_tokens import end_user_sessions

    async with _application(monkeypatch) as harness, harness.browser() as laptop, harness.browser() as phone:
        other = await harness.add_user("someone-else@example.com")
        await harness.sign_in(laptop)
        await harness.sign_in(phone)
        async with harness.browser() as outsider:
            await harness.sign_in(outsider, "someone-else@example.com")

            ended = await end_user_sessions(harness.db, str(harness.user_id), "ended_by_admin", revoked_by="admin-1")

            assert ended == 2
            assert (await laptop.get("/api/me")).status_code == 401
            assert (await _renew(phone)).json()["code"] == "session_revoked"
            assert (await outsider.get("/api/me")).status_code == 200
            record = await harness.sessions.find_one({"user_id": str(harness.user_id)})
            assert record["revoked_reason"] == "ended_by_admin" and record["revoked_by"] == "admin-1"
            assert await harness.sessions.count_documents({"user_id": str(other), "revoked_at": None}) == 1


async def test_ending_sessions_does_nothing_while_the_switch_is_off(monkeypatch) -> None:
    from rbac_backend.core.session_tokens import end_user_sessions

    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        monkeypatch.setattr(settings, "AUTH_REFRESH_SESSIONS_ENABLED", False)
        assert await end_user_sessions(harness.db, str(harness.user_id), "ended_by_admin") == 0
        assert (await harness.session_record(browser))["revoked_at"] is None


async def _credential_checker(harness, monkeypatch):
    """One controller with one lockout state, and a count of real password checks."""
    from rbac_backend.routers.auth import LoginRequest
    from rbac_backend.services import authentication_service as module

    authentication = AuthenticationService()
    authentication._db = harness.db
    controller = AuthController(
        authentication, UserService(harness.db), AuthorizationService(), RateLimiter(scope="auth"), harness.audit
    )
    checked: list = []
    real = module.verify_password

    def _counting(plain, hashed):
        checked.append(plain)
        return real(plain, hashed)

    monkeypatch.setattr(module, "verify_password", _counting)

    async def attempt(email: str, password: str):
        try:
            await controller.verify_credentials(LoginRequest(email=email, password=password), "198.51.100.9")
            return 200, ""
        except Exception as exc:  # the domain error carries its own status
            code = getattr(exc, "http_status", None) or getattr(exc, "status_code", 500)
            return code, str(getattr(exc, "message", None) or getattr(exc, "detail", exc))

    return authentication, attempt, checked


async def test_a_locked_account_answers_the_same_for_the_right_and_a_wrong_password(monkeypatch) -> None:
    async with _application(monkeypatch) as harness:
        authentication, attempt, _ = await _credential_checker(harness, monkeypatch)
        assert (await attempt(EMAIL, PASSWORD))[0] == 200
        await authentication.lock_user_account(str(harness.user_id))

        right = await attempt(EMAIL, PASSWORD)
        wrong = await attempt(EMAIL, "not the password")

        # Otherwise the lock tells a guesser which of their guesses was right.
        assert right == wrong
        assert right[0] == 401

        await authentication.unlock_user_account(str(harness.user_id))
        assert (await attempt(EMAIL, PASSWORD))[0] == 200


async def test_wrong_passwords_are_counted_and_lock_the_account(monkeypatch) -> None:
    async with _application(monkeypatch) as harness:
        authentication, attempt, _ = await _credential_checker(harness, monkeypatch)
        for _ in range(5):
            assert (await attempt(EMAIL, "not the password"))[0] == 401
        assert await authentication.is_account_locked(str(harness.user_id))
        assert (await attempt(EMAIL, PASSWORD))[0] == 401


async def test_guesses_against_a_locked_account_do_not_keep_it_locked(monkeypatch) -> None:
    async with _application(monkeypatch) as harness:
        authentication, attempt, _ = await _credential_checker(harness, monkeypatch)
        await authentication.lock_user_account(str(harness.user_id))
        for _ in range(3):
            await attempt(EMAIL, "not the password")
        assert authentication._failed_attempts.get(str(harness.user_id), 0) == 0


async def test_an_unknown_email_costs_one_password_check_like_a_known_one(monkeypatch) -> None:
    async with _application(monkeypatch) as harness:
        _, attempt, checked = await _credential_checker(harness, monkeypatch)
        known = await attempt(EMAIL, "not the password")
        after_known = len(checked)
        unknown = await attempt("nobody-here@example.com", "not the password")

        assert known == unknown
        assert after_known == 1
        assert len(checked) - after_known == 1


# ---------------------------------------------------------------------------
# Outages and records
# ---------------------------------------------------------------------------
async def test_a_store_that_cannot_answer_is_an_outage_not_a_sign_out(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        await harness.sign_in(browser)
        refresh = browser.cookies.get(REFRESH_COOKIE)

        class _Down:
            def __getattr__(self, name):
                async def fail(*args, **kwargs):
                    raise ConnectionError("the session store is not reachable")
                return fail

        monkeypatch.setattr(auth_sessions, "session_service", lambda db: _Down())
        response = await _renew(browser)

        assert response.status_code == 503
        assert "set-cookie" not in response.headers
        assert browser.cookies.get(REFRESH_COOKIE) == refresh

        monkeypatch.undo()
        monkeypatch.setattr(settings, "AUTH_REFRESH_SESSIONS_ENABLED", True)
        assert (await _renew(browser)).status_code == 200  # and the same token still works


async def test_nothing_in_the_audit_trail_or_the_session_record_contains_a_token(monkeypatch) -> None:
    async with _application(monkeypatch) as harness, harness.browser() as browser:
        seen = []
        await harness.sign_in(browser)
        seen += [browser.cookies.get(ACCESS_COOKIE), browser.cookies.get(REFRESH_COOKIE)]
        await _renew(browser, idle_seconds=0)
        seen += [browser.cookies.get(ACCESS_COOKIE), browser.cookies.get(REFRESH_COOKIE)]
        record = await harness.session_record(browser)
        await browser.post("/api/auth/logout", headers=_csrf(browser))

        stored = json.dumps(harness.audit.events, default=str) + json.dumps(record, default=str)
        assert {"login_success", "token_refresh", "logout"} <= {entry["event"] for entry in harness.audit.events}
        for token in seen:
            assert token not in stored
            assert token.split(".")[-1] not in stored  # nor the secret part on its own
