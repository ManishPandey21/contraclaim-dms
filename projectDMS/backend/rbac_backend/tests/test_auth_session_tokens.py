"""The access-token profile of a renewable session, and the settings behind it.

An access token is accepted only if this deployment minted it, as an access
token, under a key it still lists, within the lifetime it grants. Each test
changes exactly one thing about a good token and expects a refusal, so a
relaxed check shows up as the one test that names it.

The production settings checks are pinned the same way: one bad value, one
named error.
"""

from __future__ import annotations

import json
import time

import jwt
import pytest

from rbac_backend.core import session_tokens
from rbac_backend.core.config import Settings, settings
from rbac_backend.core.security import create_access_token
from rbac_backend.core.session_tokens import InvalidAccessToken, decode_access_token, issue_access_token

KEYS = {"2027-01": "a" * 40, "2027-02": "b" * 40}


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setattr(settings, "AUTH_SIGNING_KEYS", json.dumps(KEYS))
    monkeypatch.setattr(settings, "AUTH_SIGNING_ACTIVE_KID", "2027-02")
    monkeypatch.setattr(settings, "AUTH_SESSIONS_NOT_BEFORE", 0)


def _token(**overrides) -> str:
    return issue_access_token(user_id="user-1", session_id="session-1", credential_version=3, **overrides)


def _forge(claims_change=None, header_change=None, key=KEYS["2027-02"], algorithm="HS256") -> str:
    """A token like a good one, re-signed after one change."""
    good = _token()
    claims = jwt.decode(good, options={"verify_signature": False})
    header = {**jwt.get_unverified_header(good)}
    (claims_change or (lambda c: None))(claims)
    (header_change or (lambda h: None))(header)
    header.pop("alg", None)
    return jwt.encode(claims, key, algorithm=algorithm, headers=header)


def test_a_minted_token_carries_the_whole_profile_and_verifies() -> None:
    token = _token()
    header = jwt.get_unverified_header(token)
    claims = decode_access_token(token)

    assert header == {"alg": "HS256", "typ": "at+jwt", "kid": "2027-02"}
    assert claims["iss"] == settings.AUTH_TOKEN_ISSUER and claims["aud"] == settings.AUTH_TOKEN_AUDIENCE
    assert claims["sub"] == "user-1" and claims["sid"] == "session-1" and claims["cred_v"] == 3
    assert claims["exp"] - claims["iat"] == settings.AUTH_SESSION_ACCESS_TTL_SECONDS
    assert len(claims["jti"]) >= 16
    assert set(claims) == {"iss", "aud", "sub", "sid", "jti", "iat", "exp", "cred_v"}, "no entitlement travels in it"


def test_every_token_has_its_own_identifier() -> None:
    assert decode_access_token(_token())["jti"] != decode_access_token(_token())["jti"]


@pytest.mark.parametrize("claim", ["iss", "aud", "sub", "sid", "jti", "iat", "exp", "cred_v"])
def test_a_token_missing_any_claim_is_refused(claim) -> None:
    with pytest.raises(InvalidAccessToken):
        decode_access_token(_forge(lambda claims: claims.pop(claim)))


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c.update(iss="someone-else"),
        lambda c: c.update(aud="another-service"),
        lambda c: c.update(sub=""),
        lambda c: c.update(sub=42),
        lambda c: c.update(sid=""),
        lambda c: c.update(cred_v="3"),
        lambda c: c.update(cred_v=True),
        lambda c: c.update(iat=int(time.time()) + 600, exp=int(time.time()) + 900),
        lambda c: c.update(exp=c["iat"] + 24 * 3600),
        lambda c: c.update(iat=c["iat"] - 7200, exp=c["exp"] - 7200),
    ],
    ids=[
        "issuer", "audience", "empty-sub", "numeric-sub", "empty-sid", "text-generation", "boolean-generation",
        "issued-in-the-future", "lifetime-too-long", "expired",
    ],
)
def test_a_token_with_one_bad_claim_is_refused(change) -> None:
    with pytest.raises(InvalidAccessToken):
        decode_access_token(_forge(change))


def test_a_token_of_another_type_is_refused_even_when_correctly_signed() -> None:
    for typ in ("JWT", "step_up", None):
        with pytest.raises(InvalidAccessToken):
            decode_access_token(_forge(header_change=lambda h, typ=typ: h.update(typ=typ)))


def test_unsigned_and_differently_signed_tokens_are_refused() -> None:
    good = _token()
    header, payload, _signature = good.split(".")
    claims = jwt.decode(good, options={"verify_signature": False})
    unsigned = jwt.encode(claims, None, algorithm="none", headers={"typ": "at+jwt", "kid": "2027-02"})

    for token in (unsigned, f"{header}.{payload}.", _forge(algorithm="HS512"), _forge(key="c" * 40)):
        with pytest.raises(InvalidAccessToken):
            decode_access_token(token)


def test_a_token_naming_an_unknown_or_missing_key_is_refused() -> None:
    for change in (lambda h: h.update(kid="2026-12"), lambda h: h.pop("kid"), lambda h: h.update(kid="")):
        with pytest.raises(InvalidAccessToken):
            decode_access_token(_forge(header_change=change))


def test_a_token_signed_with_one_listed_key_but_naming_another_is_refused() -> None:
    with pytest.raises(InvalidAccessToken):
        decode_access_token(_forge(header_change=lambda h: h.update(kid="2027-01")))


def test_rotating_keys_keeps_old_tokens_valid_until_the_old_key_is_removed(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AUTH_SIGNING_ACTIVE_KID", "2027-01")
    old = _token()
    monkeypatch.setattr(settings, "AUTH_SIGNING_ACTIVE_KID", "2027-02")
    assert jwt.get_unverified_header(_token())["kid"] == "2027-02"
    assert decode_access_token(old)["sub"] == "user-1"

    monkeypatch.setattr(settings, "AUTH_SIGNING_KEYS", json.dumps({"2027-02": KEYS["2027-02"]}))
    with pytest.raises(InvalidAccessToken):
        decode_access_token(old)


def test_the_two_token_schemes_do_not_accept_each_other() -> None:
    earlier = create_access_token({"sub": "pat@example.com", "user_id": "user-1", "cred_v": 3})
    with pytest.raises(InvalidAccessToken):
        decode_access_token(earlier)
    with pytest.raises(jwt.PyJWTError):
        jwt.decode(_token(), settings.SECRET_KEY, algorithms=[settings.ALGORITHM])


def test_the_sign_in_cut_off_refuses_tokens_issued_before_it(monkeypatch) -> None:
    token = _token()
    monkeypatch.setattr(settings, "AUTH_SESSIONS_NOT_BEFORE", int(time.time()) + 5)
    with pytest.raises(InvalidAccessToken):
        decode_access_token(token)


@pytest.mark.parametrize("junk", ["", None, 7, "not-a-token", "a.b.c", "x" * 5000])
def test_junk_is_refused_without_raising_anything_else(junk) -> None:
    with pytest.raises(InvalidAccessToken):
        decode_access_token(junk)


def test_without_configured_keys_the_fallbacks_are_distinct_from_the_application_secret() -> None:
    settings_keys = settings.AUTH_SIGNING_KEYS
    try:
        object.__setattr__(settings, "AUTH_SIGNING_KEYS", "")
        key = session_tokens.signing_keys()["dev"]
    finally:
        object.__setattr__(settings, "AUTH_SIGNING_KEYS", settings_keys)
    assert key != settings.SECRET_KEY
    assert session_tokens.refresh_digest_key() != key.encode()


# ---------------------------------------------------------------------------
# Production settings
# ---------------------------------------------------------------------------
GOOD = dict(
    SECRET_KEY="s" * 40,
    AUTH_REFRESH_SESSIONS_ENABLED=True,
    AUTH_SIGNING_KEYS=json.dumps(KEYS),
    AUTH_SIGNING_ACTIVE_KID="2027-02",
    AUTH_REFRESH_DIGEST_KEY="d" * 40,
    AUTH_CSRF_KEY="c" * 40,
)


def _errors(**overrides) -> list[str]:
    return Settings(**{**GOOD, **overrides}).renewable_session_configuration_errors()


def test_the_documented_production_values_pass() -> None:
    assert _errors() == []
    configured = Settings(**GOOD)
    assert (configured.AUTH_SESSION_ACCESS_TTL_SECONDS, configured.AUTH_SESSION_IDLE_SECONDS) == (600, 1800)
    assert configured.AUTH_SESSION_ABSOLUTE_SECONDS == 12 * 3600
    assert configured.AUTH_PRIVILEGED_SESSION_IDLE_SECONDS == 900
    assert configured.AUTH_PRIVILEGED_SESSION_ABSOLUTE_SECONDS == 8 * 3600
    assert configured.AUTH_REFRESH_RETRY_WINDOW_SECONDS == 10


def test_the_switch_is_off_unless_it_is_turned_on() -> None:
    assert Settings(SECRET_KEY="s" * 40).AUTH_REFRESH_SESSIONS_ENABLED is False


@pytest.mark.parametrize(
    "overrides, expected",
    [
        ({"AUTH_SIGNING_KEYS": ""}, "AUTH_SIGNING_KEYS must list at least one"),
        ({"AUTH_SIGNING_KEYS": "not json"}, "AUTH_SIGNING_KEYS must be a JSON object"),
        ({"AUTH_SIGNING_KEYS": json.dumps(["a" * 40])}, "AUTH_SIGNING_KEYS must be a JSON object"),
        ({"AUTH_SIGNING_KEYS": json.dumps({"k": "short"}), "AUTH_SIGNING_ACTIVE_KID": "k"}, "at least 32 characters"),
        ({"AUTH_SIGNING_KEYS": json.dumps({"k": "s" * 40}), "AUTH_SIGNING_ACTIVE_KID": "k"}, "must not reuse SECRET_KEY"),
        ({"AUTH_SIGNING_ACTIVE_KID": "gone"}, "AUTH_SIGNING_ACTIVE_KID must name a key"),
        ({"AUTH_SIGNING_ACTIVE_KID": ""}, "AUTH_SIGNING_ACTIVE_KID must name a key"),
        ({"AUTH_REFRESH_DIGEST_KEY": ""}, "AUTH_REFRESH_DIGEST_KEY must be at least 32"),
        ({"AUTH_REFRESH_DIGEST_KEY": "s" * 40}, "AUTH_REFRESH_DIGEST_KEY must not reuse"),
        ({"AUTH_REFRESH_DIGEST_KEY": "a" * 40}, "AUTH_REFRESH_DIGEST_KEY must not reuse"),
        ({"AUTH_CSRF_KEY": "short"}, "AUTH_CSRF_KEY must be at least 32"),
        ({"AUTH_CSRF_KEY": "d" * 40}, "AUTH_CSRF_KEY must not reuse"),
        ({"AUTH_CSRF_KEY": "s" * 40}, "AUTH_CSRF_KEY must not reuse"),
        ({"AUTH_SESSION_ACCESS_TTL_SECONDS": 3600}, "AUTH_SESSION_ACCESS_TTL_SECONDS must be between"),
        ({"AUTH_REFRESH_RETRY_WINDOW_SECONDS": 300}, "AUTH_REFRESH_RETRY_WINDOW_SECONDS must not exceed 30"),
        ({"AUTH_SESSION_IDLE_SECONDS": 7200}, "AUTH_SESSION_IDLE_SECONDS must not exceed 3600"),
        ({"AUTH_SESSION_ABSOLUTE_SECONDS": 7 * 86400}, "AUTH_SESSION_ABSOLUTE_SECONDS must not exceed 86400"),
        ({"AUTH_PRIVILEGED_SESSION_ABSOLUTE_SECONDS": 600}, "must not exceed AUTH_PRIVILEGED_SESSION_ABSOLUTE_SECONDS"),
        ({"AUTH_SESSION_ACCESS_TTL_SECONDS": 900}, "must be shorter than the idle limits"),
        ({"AUTH_TOKEN_ISSUER": " "}, "AUTH_TOKEN_ISSUER and AUTH_TOKEN_AUDIENCE must be set"),
    ],
)
def test_production_refuses_one_bad_value_with_a_named_error(overrides, expected) -> None:
    errors = _errors(**overrides)
    assert any(expected in error for error in errors), errors


def test_production_start_up_applies_these_checks_only_when_the_switch_is_on() -> None:
    from rbac_backend.tests.test_auth_session_basics import _production_errors

    assert "AUTH_SIGNING_KEYS" in _production_errors(AUTH_REFRESH_SESSIONS_ENABLED=True)
    assert "AUTH_REFRESH_DIGEST_KEY" in _production_errors(AUTH_REFRESH_SESSIONS_ENABLED=True)
    assert "AUTH_SIGNING_KEYS" not in _production_errors()
    configured = {key: value for key, value in GOOD.items() if key != "SECRET_KEY"}
    for name in ("AUTH_SIGNING_KEYS", "AUTH_REFRESH_DIGEST_KEY", "AUTH_CSRF_KEY", "AUTH_SESSION_"):
        assert name not in _production_errors(**configured)
