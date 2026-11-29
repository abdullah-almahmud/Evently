"""
Race-condition tests. They need real row locks, so they only run on PostgreSQL:

    TEST_DATABASE_URL=postgresql+asyncpg://user:pass@localhost/evently_test pytest tests/test_concurrency_pg.py

WARNING: the target database is DROPPED and recreated for every test. Use a scratch database.
"""
import asyncio
import os

import pytest

import app.api.v1.checkin as checkin_module
from app.models import Event, Ticket, TicketTier, UserRole
from tests.factories import auth, book, get_row, make_event, make_seat, make_user, make_venue
from tests.test_checkin import CHECKIN, _issued_ticket

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="needs PostgreSQL row locks")

API = "/api/v1"


async def test_concurrent_bookings_cannot_oversell_the_last_ticket(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    event, (tier,) = await make_event(session_factory, organizer, tiers=[("Scarce", "10.00", 1, 4)])
    buyers = [await make_user(session_factory) for _ in range(8)]
    results = await asyncio.gather(*(book(client, buyer, event, tier) for buyer in buyers))
    assert sorted(r.status_code for r in results) == [201] + [400] * 7
    assert (await get_row(session_factory, TicketTier, tier.id)).available_quantity == 0


async def test_one_user_cannot_beat_the_per_user_limit_by_double_submitting(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    event, (tier,) = await make_event(session_factory, organizer, tiers=[("General", "10.00", 50, 1)])
    buyer = await make_user(session_factory)
    results = await asyncio.gather(*(book(client, buyer, event, tier) for _ in range(5)))
    assert sorted(r.status_code for r in results) == [201] + [400] * 4


async def test_simultaneous_scans_admit_a_ticket_exactly_once(client, session_factory, monkeypatch):
    _, staff, _, _, ticket = await _issued_ticket(client, session_factory)
    scanners, arrived, all_have_read = 6, 0, asyncio.Event()
    real_authorize = checkin_module._is_staff_or_organizer

    async def after_reading_ticket(user, event_id, db):
        """Hold every request until all of them have read the ticket as ACTIVE, then release at once."""
        nonlocal arrived
        allowed = await real_authorize(user, event_id, db)
        arrived += 1
        if arrived == scanners:
            all_have_read.set()
        await asyncio.wait_for(all_have_read.wait(), timeout=10)
        return allowed

    monkeypatch.setattr(checkin_module, "_is_staff_or_organizer", after_reading_ticket)
    scans = await asyncio.gather(
        *(client.post(CHECKIN, json={"qr_code": ticket["qr_code"]}, headers=auth(staff)) for _ in range(scanners))
    )
    assert sum(1 for r in scans if r.json()["valid"]) == 1


async def test_double_cancel_restores_stock_once(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    buyer = await make_user(session_factory)
    event, (tier,) = await make_event(session_factory, organizer, tiers=[("General", "10.00", 5, 4)])
    booking_id = (await book(client, buyer, event, tier, quantity=2)).json()["id"]
    results = await asyncio.gather(
        *(client.post(f"{API}/bookings/{booking_id}/cancel", headers=auth(buyer)) for _ in range(4))
    )
    assert sorted(r.status_code for r in results) == [200, 400, 400, 400]
    assert (await get_row(session_factory, TicketTier, tier.id)).available_quantity == 5


async def test_concurrent_payment_confirmations_issue_tickets_once(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    buyer = await make_user(session_factory)
    event, (tier,) = await make_event(session_factory, organizer, tiers=[("General", "10.00", 5, 4)])
    booking_id = (await book(client, buyer, event, tier, quantity=2)).json()["id"]
    results = await asyncio.gather(
        *(client.post(f"{API}/payments/confirm/{booking_id}", headers=auth(buyer)) for _ in range(4))
    )
    assert all(r.status_code == 200 for r in results)
    async with session_factory() as s:
        from sqlalchemy import func, select

        assert (await s.execute(select(func.count(Ticket.id)))).scalar_one() == 2  # not 2 x 4


async def test_two_users_cannot_hold_the_same_seat(client, session_factory, monkeypatch):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models import LayoutType, VenueSection

    # Force the race: every request pauses right after it looked for existing holds, so all of them
    # see "seat is free". Only the row lock can then stop a double hold (a locked request cannot
    # reach this point until the winner commits, hence the short timeout instead of a hard wait).
    readers, arrived, all_have_read = 6, 0, asyncio.Event()
    original_execute = AsyncSession.execute

    async def execute(self, statement, *args, **kwargs):
        nonlocal arrived
        result = await original_execute(self, statement, *args, **kwargs)
        sql = str(statement)
        if sql.lstrip().startswith("SELECT") and "FROM seat_holds" in sql and "seat_holds.status" in sql:
            arrived += 1
            if arrived >= readers:
                all_have_read.set()
            try:
                await asyncio.wait_for(all_have_read.wait(), timeout=0.3)
            except asyncio.TimeoutError:
                pass
        return result

    monkeypatch.setattr(AsyncSession, "execute", execute)

    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    venue = await make_venue(session_factory, organizer, LayoutType.SEATED, sections=[(1, 5)])
    event, (tier,) = await make_event(
        session_factory, organizer, tiers=[("Seat", "0.00", 5, 4)], venue=venue, seated=True
    )
    async with session_factory() as s:
        (await s.get(Event, event.id)).seat_hold_enabled = True
        section = (await s.execute(select(VenueSection).where(VenueSection.venue_id == venue.id))).scalars().first()
        await s.commit()
    seat = await make_seat(session_factory, event, tier, section)
    users = [await make_user(session_factory) for _ in range(6)]
    results = await asyncio.gather(
        *(client.post(f"{API}/events/{event.id}/seats/{seat.id}/hold", headers=auth(u)) for u in users)
    )
    assert sorted(r.status_code for r in results) == [200] + [409] * 5
