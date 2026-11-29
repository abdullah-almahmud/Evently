from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import jwt
import pytest

from app.core.config import DEFAULT_SECRET_KEY, Settings, settings
from app.core.security import create_access_token, create_qr_token, create_refresh_token
from app.models import User
from tests.factories import PASSWORD, auth, get_row, make_user

BASE = "/api/v1/auth"


# ── token confusion ───────────────────────────────────────────────────────────

async def test_refresh_token_cannot_be_used_as_access_token(client, session_factory):
    user = await make_user(session_factory)
    ok = await client.get("/api/v1/users/me", headers=auth(user))
    refresh = create_refresh_token({"sub": str(user.id)})
    replay = await client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {refresh}"})
    assert ok.status_code == 200
    assert replay.status_code == 401


async def test_access_and_qr_tokens_cannot_be_used_as_refresh_token(client, session_factory):
    user = await make_user(session_factory)
    for token in (
        create_access_token({"sub": str(user.id)}),
        create_qr_token(str(user.id), str(user.id), str(user.id)),
    ):
        r = await client.post(f"{BASE}/refresh", json={"refresh_token": token})
        assert r.status_code == 401
    good = await client.post(f"{BASE}/refresh", json={"refresh_token": create_refresh_token({"sub": str(user.id)})})
    assert good.status_code == 200


async def test_qr_token_cannot_authenticate_api_calls(client, session_factory):
    user = await make_user(session_factory)
    qr = create_qr_token(str(user.id), str(user.id), str(user.id))
    r = await client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {qr}"})
    assert r.status_code == 401


async def test_token_without_expiry_is_rejected(client, session_factory):
    user = await make_user(session_factory)
    forever = jwt.encode({"sub": str(user.id), "type": "access"}, settings.SECRET_KEY, algorithm="HS256")
    r = await client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {forever}"})
    assert r.status_code == 401


async def test_expired_and_wrong_key_tokens_are_rejected(client, session_factory):
    user = await make_user(session_factory)
    claims = {"sub": str(user.id), "type": "access"}
    expired = jwt.encode({**claims, "exp": datetime.now(timezone.utc) - timedelta(minutes=1)}, settings.SECRET_KEY)
    forged = jwt.encode({**claims, "exp": datetime.now(timezone.utc) + timedelta(minutes=5)}, "another-key" * 4)
    for token in (expired, forged):
        r = await client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401


async def test_deactivated_user_loses_access_immediately(client, session_factory):
    user = await make_user(session_factory, is_active=False)
    assert (await client.get("/api/v1/users/me", headers=auth(user))).status_code == 401


# ── registration / login ──────────────────────────────────────────────────────

def _register_payload(**over):
    body = {"email": "new@example.com", "username": "newuser", "password": PASSWORD, "full_name": "New User"}
    body.update(over)
    return body


async def test_password_longer_than_72_bytes_can_log_in(client):
    long_password = "A" * 100 + "1!"
    reg = await client.post(f"{BASE}/register", json=_register_payload(password=long_password))
    assert reg.status_code == 201
    login = await client.post(f"{BASE}/login", json={"email": "new@example.com", "password": long_password})
    assert login.status_code == 200


async def test_register_rejects_short_and_oversized_passwords(client):
    short = await client.post(f"{BASE}/register", json=_register_payload(password="short7!"))
    huge = await client.post(f"{BASE}/register", json=_register_payload(password="x" * 129))
    assert short.status_code == 422
    assert huge.status_code == 422


async def test_duplicate_registration_is_rejected(client):
    assert (await client.post(f"{BASE}/register", json=_register_payload())).status_code == 201
    dup = await client.post(f"{BASE}/register", json=_register_payload(username="other"))
    assert dup.status_code == 400


async def test_unknown_email_and_wrong_password_give_identical_errors(client, session_factory):
    user = await make_user(session_factory)
    wrong = await client.post(f"{BASE}/login", json={"email": user.email, "password": "Wrong-password1"})
    unknown = await client.post(f"{BASE}/login", json={"email": "nobody@example.com", "password": "Wrong-password1"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()


async def test_login_is_blocked_after_repeated_failures(client, session_factory):
    user = await make_user(session_factory)
    other = await make_user(session_factory)
    bad = {"email": user.email, "password": "Wrong-password1"}
    for _ in range(10):
        assert (await client.post(f"{BASE}/login", json=bad)).status_code == 401
    blocked = await client.post(f"{BASE}/login", json=bad)
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0
    # even the right password is refused during the lockout; other accounts are unaffected
    assert (await client.post(f"{BASE}/login", json={"email": user.email, "password": PASSWORD})).status_code == 429
    assert (await client.post(f"{BASE}/login", json={"email": other.email, "password": PASSWORD})).status_code == 200


async def test_successful_login_resets_failure_count(client, session_factory):
    user = await make_user(session_factory)
    bad = {"email": user.email, "password": "Wrong-password1"}
    for _ in range(9):
        await client.post(f"{BASE}/login", json=bad)
    assert (await client.post(f"{BASE}/login", json={"email": user.email, "password": PASSWORD})).status_code == 200
    for _ in range(9):
        assert (await client.post(f"{BASE}/login", json=bad)).status_code == 401


# ── Google OAuth ──────────────────────────────────────────────────────────────

async def test_google_callback_requires_matching_state_cookie(client, monkeypatch):
    r = await client.get(f"{BASE}/google/callback", params={"code": "c", "state": "attacker-state"})
    assert r.status_code in (302, 307)
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["invalid_state"]

    client.cookies.set("oauth_state", "real-state")
    mismatch = await client.get(f"{BASE}/google/callback", params={"code": "c", "state": "other-state"})
    assert parse_qs(urlparse(mismatch.headers["location"]).query)["error"] == ["invalid_state"]


async def test_google_login_binds_state_to_browser_cookie(client, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "client-id")
    r = await client.get(f"{BASE}/google")
    cookie = r.headers["set-cookie"]
    state_in_url = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    assert f"oauth_state={state_in_url}" in cookie
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie


class _FakeGoogle:
    profile: dict = {}

    def __init__(self, **_kwargs):
        pass

    async def fetch_token(self, *_args, **_kwargs):
        return {"access_token": "g"}

    async def get(self, *_args, **_kwargs):
        return SimpleNamespace(json=lambda: _FakeGoogle.profile)


@pytest.fixture
def google(monkeypatch):
    monkeypatch.setattr("app.api.v1.auth.AsyncOAuth2Client", _FakeGoogle)

    async def callback(client, profile):
        _FakeGoogle.profile = profile
        client.cookies.set("oauth_state", "s1")
        return await client.get(f"{BASE}/google/callback", params={"code": "c", "state": "s1"})

    return callback


async def test_google_tokens_travel_in_fragment_not_query(client, google):
    r = await google(client, {"sub": "g-1", "email": "g@example.com", "email_verified": True, "name": "G"})
    location = urlparse(r.headers["location"])
    assert location.query == ""
    assert {"access_token", "refresh_token"} <= set(parse_qs(location.fragment))
    assert r.headers["cache-control"] == "no-store"


async def test_google_rejects_unverified_email_and_never_links_account(client, session_factory, google):
    victim = await make_user(session_factory)
    r = await google(client, {"sub": "g-2", "email": victim.email, "email_verified": False})
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["email_not_verified"]
    assert (await get_row(session_factory, User, victim.id)).google_id is None


async def test_google_links_verified_email_to_existing_account(client, session_factory, google):
    existing = await make_user(session_factory)
    r = await google(client, {"sub": "g-3", "email": existing.email, "email_verified": True})
    assert "access_token" in parse_qs(urlparse(r.headers["location"]).fragment)
    assert (await get_row(session_factory, User, existing.id)).google_id == "g-3"


async def test_google_refuses_disabled_account(client, session_factory, google):
    disabled = await make_user(session_factory, is_active=False)
    r = await google(client, {"sub": "g-4", "email": disabled.email, "email_verified": True})
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["account_disabled"]


async def test_google_error_param_is_url_encoded(client):
    client.cookies.set("oauth_state", "s1")
    r = await client.get(f"{BASE}/google/callback", params={"state": "s1", "error": "x&access_token=evil"})
    query = parse_qs(urlparse(r.headers["location"]).query)
    assert "access_token" not in query
    assert query["error"] == ["x&access_token=evil"]


# ── configuration ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("weak", [DEFAULT_SECRET_KEY, "change-this-to-a-very-secure-32-char-random-secret-key-in-production", "short"])
def test_production_refuses_weak_secret_key(weak):
    with pytest.raises(ValueError):
        Settings(ENVIRONMENT="production", SECRET_KEY=weak, _env_file=None)


def test_production_accepts_strong_secret_key():
    assert Settings(ENVIRONMENT="production", SECRET_KEY="k" * 48, _env_file=None).is_production
