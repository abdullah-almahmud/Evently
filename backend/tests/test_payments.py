from decimal import Decimal

import pytest
from sqlalchemy import func, select

import app.api.v1.payments as payments_module
import app.services.payment_service as payment_service
from app.core.config import settings
from app.models import Booking, BookingStatus, Payment, PaymentStatus, Ticket, TicketTier, UserRole
from tests.factories import auth, book, get_row, make_event, make_user

PAY = "/api/v1/payments"


async def _paid_booking(client, sf):
    organizer = await make_user(sf, UserRole.ORGANIZER)
    buyer = await make_user(sf)
    event, (tier,) = await make_event(sf, organizer, tiers=[("General", "100.00", 10, 4)])
    created = await book(client, buyer, event, tier)
    assert created.status_code == 201 and created.json()["status"] == "PENDING"
    return buyer, event, tier, created.json()["id"]


async def _initiate(client, buyer, booking_id) -> str:
    r = await client.post(f"{PAY}/initiate/{booking_id}", headers=auth(buyer))
    assert r.status_code == 200 and r.json()["mode"] == "sandbox"
    return r.json()["tran_id"]


def _enable_gateway(monkeypatch):
    monkeypatch.setattr(settings, "SSLCOMMERZ_STORE_ID", "store-id")
    monkeypatch.setattr(settings, "SSLCOMMERZ_STORE_PASSWORD", "store-pass")


async def _ticket_count(sf, booking_id) -> int:
    async with sf() as s:
        return (await s.execute(select(func.count(Ticket.id)))).scalar_one()


# ── the "pay yourself" bypass ─────────────────────────────────────────────────

async def test_sandbox_confirm_still_works_in_development(client, session_factory):
    buyer, _, _, booking_id = await _paid_booking(client, session_factory)
    r = await client.post(f"{PAY}/confirm/{booking_id}", headers=auth(buyer))
    assert r.status_code == 200
    assert r.json()["status"] == "CONFIRMED" and len(r.json()["tickets"]) == 1


async def test_sandbox_confirm_is_refused_when_gateway_is_configured(client, session_factory, monkeypatch):
    buyer, _, _, booking_id = await _paid_booking(client, session_factory)
    _enable_gateway(monkeypatch)
    r = await client.post(f"{PAY}/confirm/{booking_id}", headers=auth(buyer))
    assert r.status_code == 403
    assert (await get_row(session_factory, Booking, booking_id_uuid(booking_id))).status == BookingStatus.PENDING
    assert await _ticket_count(session_factory, booking_id) == 0


async def test_sandbox_confirm_is_refused_in_production(client, session_factory, monkeypatch):
    buyer, _, _, booking_id = await _paid_booking(client, session_factory)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    r = await client.post(f"{PAY}/confirm/{booking_id}", headers=auth(buyer))
    assert r.status_code == 403
    assert await _ticket_count(session_factory, booking_id) == 0


async def test_production_without_gateway_cannot_start_payment(client, session_factory, monkeypatch):
    buyer, _, _, booking_id = await _paid_booking(client, session_factory)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    r = await client.post(f"{PAY}/initiate/{booking_id}", headers=auth(buyer))
    assert r.status_code == 503


async def test_other_users_cannot_pay_or_confirm_someone_elses_booking(client, session_factory):
    _, _, _, booking_id = await _paid_booking(client, session_factory)
    stranger = await make_user(session_factory)
    assert (await client.post(f"{PAY}/initiate/{booking_id}", headers=auth(stranger))).status_code == 403
    assert (await client.post(f"{PAY}/confirm/{booking_id}", headers=auth(stranger))).status_code == 403


# ── forged / replayed gateway callbacks ───────────────────────────────────────

async def test_forged_ipn_is_rejected_and_booking_stays_pending(client, session_factory):
    buyer, _, _, booking_id = await _paid_booking(client, session_factory)
    tran_id = await _initiate(client, buyer, booking_id)  # tran_id is known to the attacker (the buyer)
    r = await client.post(f"{PAY}/ipn", data={"tran_id": tran_id, "val_id": "FAKE", "status": "VALID"})
    assert r.status_code == 400
    assert (await get_row(session_factory, Booking, booking_id_uuid(booking_id))).status == BookingStatus.PENDING


async def test_forged_failure_notice_cannot_flip_payment_state(client, session_factory):
    buyer, _, _, booking_id = await _paid_booking(client, session_factory)
    tran_id = await _initiate(client, buyer, booking_id)
    await client.post(f"{PAY}/ipn", data={"tran_id": tran_id, "status": "FAILED"})
    async with session_factory() as s:
        payment = (await s.execute(select(Payment).where(Payment.tran_id == tran_id))).scalar_one()
    assert payment.status == PaymentStatus.PENDING


async def test_success_redirect_without_gateway_proof_does_not_confirm(client, session_factory):
    buyer, _, _, booking_id = await _paid_booking(client, session_factory)
    tran_id = await _initiate(client, buyer, booking_id)
    r = await client.post(f"{PAY}/success", data={"tran_id": tran_id, "val_id": "FAKE"})
    assert r.status_code == 303 and r.headers["location"].endswith("payment=failed")
    assert (await get_row(session_factory, Booking, booking_id_uuid(booking_id))).status == BookingStatus.PENDING


async def test_verified_ipn_confirms_once_and_is_idempotent(client, session_factory, monkeypatch):
    buyer, _, _, booking_id = await _paid_booking(client, session_factory)
    tran_id = await _initiate(client, buyer, booking_id)
    _enable_gateway(monkeypatch)

    async def gateway_vouches(val_id, expected_tran_id, expected_amount):
        assert expected_tran_id == tran_id and expected_amount == Decimal("100.00")
        return {"status": "VALID", "val_id": val_id}

    monkeypatch.setattr(payments_module, "validate_payment", gateway_vouches)
    for _ in range(2):  # gateways retry IPNs
        r = await client.post(f"{PAY}/ipn", data={"tran_id": tran_id, "val_id": "V-1"})
        assert r.status_code == 200 and r.json() == {"status": "confirmed"}
    assert (await get_row(session_factory, Booking, booking_id_uuid(booking_id))).status == BookingStatus.CONFIRMED
    assert await _ticket_count(session_factory, booking_id) == 1


async def test_payment_cannot_resurrect_a_cancelled_booking(client, session_factory, monkeypatch):
    buyer, _, tier, booking_id = await _paid_booking(client, session_factory)
    tran_id = await _initiate(client, buyer, booking_id)
    cancelled = await client.post(f"/api/v1/bookings/{booking_id}/cancel", headers=auth(buyer))
    assert cancelled.status_code == 200
    _enable_gateway(monkeypatch)

    async def gateway_vouches(*_args):
        return {"status": "VALID"}

    monkeypatch.setattr(payments_module, "validate_payment", gateway_vouches)
    r = await client.post(f"{PAY}/ipn", data={"tran_id": tran_id, "val_id": "V-1"})
    assert r.status_code == 400
    assert (await get_row(session_factory, Booking, booking_id_uuid(booking_id))).status == BookingStatus.CANCELLED
    assert await _ticket_count(session_factory, booking_id) == 0
    assert (await get_row(session_factory, TicketTier, tier.id)).available_quantity == 10  # stock restored once only


async def test_gateway_failure_does_not_fall_back_to_free_sandbox(client, session_factory, monkeypatch):
    buyer, _, _, booking_id = await _paid_booking(client, session_factory)
    _enable_gateway(monkeypatch)

    class Down:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, *_a, **_kw):
            raise ConnectionError("gateway down")

    monkeypatch.setattr(payments_module.httpx, "AsyncClient", Down)
    r = await client.post(f"{PAY}/initiate/{booking_id}", headers=auth(buyer))
    assert r.status_code == 502  # previously silently returned mode=sandbox, which allowed /confirm


async def test_gateway_callbacks_point_at_this_api_not_the_spa(client, session_factory, monkeypatch):
    buyer, _, _, booking_id = await _paid_booking(client, session_factory)
    _enable_gateway(monkeypatch)
    sent = {}

    class Gateway:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, url, data=None):
            sent.update(data)
            return type("R", (), {"json": lambda self: {"status": "SUCCESS", "GatewayPageURL": "https://pay.example/x"}})()

    monkeypatch.setattr(payments_module.httpx, "AsyncClient", Gateway)
    r = await client.post(f"{PAY}/initiate/{booking_id}", headers=auth(buyer))
    assert r.status_code == 200 and r.json()["mode"] == "sslcommerz"
    for key in ("success_url", "fail_url", "cancel_url", "ipn_url"):
        assert sent[key].startswith("http://localhost:8000/api/v1/payments/")
    assert sent["total_amount"] == "100.00"


# ── gateway validation (unit) ─────────────────────────────────────────────────

def _fake_validator(monkeypatch, payload):
    class Validator:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, url, params=None):
            assert "store_passwd" in params  # sent as a param (URL-encoded), never f-string'd into the URL
            return type("R", (), {"json": lambda self: payload})()

    monkeypatch.setattr(payment_service.httpx, "AsyncClient", Validator)


GOOD = {"status": "VALID", "tran_id": "EVT-1", "amount": "100.00", "currency_type": "BDT", "risk_level": "0"}


async def test_validate_payment_accepts_a_matching_transaction(monkeypatch):
    _enable_gateway(monkeypatch)
    _fake_validator(monkeypatch, GOOD)
    assert await payment_service.validate_payment("V1", "EVT-1", Decimal("100.00")) == GOOD


@pytest.mark.parametrize(
    "override",
    [
        {"status": "FAILED"},
        {"tran_id": "EVT-OTHER"},      # valid payment for a different order
        {"amount": "1.00"},            # underpaid
        {"amount": "oops"},
        {"currency_type": "USD"},
        {"risk_level": "1"},           # gateway flags as risky
    ],
)
async def test_validate_payment_rejects_every_mismatch(monkeypatch, override):
    _enable_gateway(monkeypatch)
    _fake_validator(monkeypatch, {**GOOD, **override})
    assert await payment_service.validate_payment("V1", "EVT-1", Decimal("100.00")) is None


async def test_validate_payment_fails_closed_without_credentials_or_val_id(monkeypatch):
    _fake_validator(monkeypatch, GOOD)
    assert await payment_service.validate_payment("V1", "EVT-1", Decimal("100.00")) is None  # no gateway configured
    _enable_gateway(monkeypatch)
    assert await payment_service.validate_payment("", "EVT-1", Decimal("100.00")) is None


def booking_id_uuid(value: str):
    import uuid

    return uuid.UUID(value)
