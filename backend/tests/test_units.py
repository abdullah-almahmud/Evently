import uuid

import pytest
from fastapi import HTTPException
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.core.rate_limit as rate_limit
import app.api.v1.websocket_routes as ws_module
from app.core.rate_limit import FailureLimiter
from app.core.config import settings
from app.core.security import DUMMY_PASSWORD_HASH, get_password_hash, verify_password
from app.main import app


def test_password_hash_round_trips_beyond_bcrypt_limit():
    password = "é" * 60  # 120 bytes
    hashed = get_password_hash(password)
    assert verify_password(password, hashed)
    assert not verify_password("different", hashed)


def test_dummy_hash_is_a_real_bcrypt_hash():
    assert verify_password("anything", DUMMY_PASSWORD_HASH) is False  # parses fine, just never matches


def test_failure_limiter_window_and_reset(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: now[0])
    limiter = FailureLimiter(max_failures=3, window_seconds=60)
    for _ in range(3):
        limiter.check("k")
        limiter.fail("k")
    with pytest.raises(HTTPException) as blocked:
        limiter.check("k")
    assert blocked.value.status_code == 429
    limiter.check("other")  # keys are independent
    now[0] += 61  # window slides past the old failures
    limiter.check("k")
    limiter.fail("k")
    limiter.reset("k")
    for _ in range(3):
        limiter.check("k")
        limiter.fail("k")


def test_failure_limiter_does_not_grow_without_bound(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: now[0])
    limiter = FailureLimiter(max_failures=3, window_seconds=10)
    for i in range(FailureLimiter._MAX_KEYS + 5):
        limiter.fail(f"user-{i}")
    now[0] += 11
    limiter.fail("trigger-purge")
    assert len(limiter._failures) < 10


async def test_email_templates_escape_user_controlled_text(monkeypatch):
    import resend

    from app.services import email_service

    sent = {}
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_live_key")
    monkeypatch.setattr(resend.Emails, "send", staticmethod(lambda params: sent.update(params) or {"id": "1"}))
    await email_service.send_booking_confirmation(
        to_email="a@example.com",
        user_name="<img src=x onerror=alert(1)>",
        event_title='<a href="https://evil.example">Claim your prize</a>',
        event_date="today",
        ticket_qr_code="qr",
        booking_id="b1",
    )
    assert "<img" not in sent["html"] and "<a href" not in sent["html"]
    assert "&lt;a href=&quot;https://evil.example&quot;&gt;" in sent["html"]


def test_websocket_rejects_non_uuid_event_ids_and_accepts_real_ones():
    http = TestClient(app)  # no `with`: skips the DB/Redis lifespan
    with pytest.raises(WebSocketDisconnect):
        with http.websocket_connect("/api/v1/ws/events/not-a-uuid"):
            pass
    with http.websocket_connect(f"/api/v1/ws/events/{uuid.uuid4()}") as socket:
        assert socket.receive_json()["type"] == "connected"
        socket.send_text("ping")
        assert socket.receive_json() == {"type": "pong"}


def test_websocket_room_capacity_is_capped(monkeypatch):
    monkeypatch.setattr(ws_module, "MAX_CLIENTS_PER_ROOM", 1)
    event_id = str(uuid.uuid4())
    http = TestClient(app)
    with http.websocket_connect(f"/api/v1/ws/events/{event_id}") as first:
        assert first.receive_json()["type"] == "connected"
        with pytest.raises(WebSocketDisconnect):
            with http.websocket_connect(f"/api/v1/ws/events/{event_id}"):
                pass
