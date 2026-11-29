from datetime import datetime, timedelta, timezone

import jwt
from sqlalchemy import update

import app.api.v1.checkin as checkin_module
from app.core.config import settings
from app.core.security import create_access_token, create_refresh_token
from app.models import LayoutType, Ticket, TicketStatus, UserRole
from tests.factories import auth, book, get_row, make_event, make_seat, make_staff, make_user, make_venue

CHECKIN = "/api/v1/checkin/validate"


async def _issued_ticket(client, sf, *, seated: bool = False):
    """Returns (organizer, staff, attendee, event, ticket_json)."""
    organizer = await make_user(sf, UserRole.ORGANIZER)
    staff = await make_user(sf)
    attendee = await make_user(sf)
    seat_id = None
    venue = None
    if seated:
        venue = await make_venue(sf, organizer, LayoutType.SEATED, sections=[(1, 5)])
    event, (tier,) = await make_event(sf, organizer, tiers=[("Free", "0.00", 10, 4)], venue=venue, seated=seated)
    if seated:
        from sqlalchemy import select

        from app.models import VenueSection

        async with sf() as s:
            section = (await s.execute(select(VenueSection).where(VenueSection.venue_id == venue.id))).scalars().first()
        seat_id = (await make_seat(sf, event, tier, section)).id
    await make_staff(sf, event, staff, organizer)
    booked = await book(client, attendee, event, tier, seat_id=seat_id)
    assert booked.status_code == 201, booked.text
    return organizer, staff, attendee, event, booked.json()["tickets"][0]


async def _scan(client, user, qr):
    return await client.post(CHECKIN, json={"qr_code": qr}, headers=auth(user))


async def test_staff_can_check_in_once_and_second_scan_is_rejected(client, session_factory):
    _, staff, _, _, ticket = await _issued_ticket(client, session_factory)
    first = await _scan(client, staff, ticket["qr_code"])
    second = await _scan(client, staff, ticket["qr_code"])
    assert first.status_code == 200 and first.json()["valid"] is True
    assert first.json()["ticket"]["status"] == "USED"
    assert second.json()["valid"] is False and "already used" in second.json()["message"]


async def test_strangers_get_403_and_learn_nothing_about_a_ticket(client, session_factory):
    _, staff, _, _, ticket = await _issued_ticket(client, session_factory)
    stranger = await make_user(session_factory)
    assert (await _scan(client, stranger, ticket["qr_code"])).status_code == 403
    await _scan(client, staff, ticket["qr_code"])
    after_use = await _scan(client, stranger, ticket["qr_code"])
    assert after_use.status_code == 403  # used to answer "already used, checked in at ..." to anyone logged in
    assert "checked in" not in after_use.text


async def test_non_qr_tokens_are_rejected(client, session_factory):
    _, staff, attendee, _, _ = await _issued_ticket(client, session_factory)
    for token in (create_access_token({"sub": str(attendee.id)}), create_refresh_token({"sub": str(attendee.id)}), "garbage"):
        r = await _scan(client, staff, token)
        assert r.status_code == 200 and r.json()["valid"] is False


async def test_signed_token_of_the_wrong_type_is_rejected_even_with_ticket_claims(client, session_factory):
    _, staff, _, event, ticket = await _issued_ticket(client, session_factory)
    claims = {
        "sub": ticket["id"],
        "ticket_id": ticket["id"],
        "event_id": str(event.id),
        "type": "access",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    r = await _scan(client, staff, jwt.encode(claims, settings.SECRET_KEY, algorithm="HS256"))
    assert r.status_code == 200 and r.json()["valid"] is False


async def test_admin_check_in_does_not_crash(client, session_factory):
    _, _, _, _, ticket = await _issued_ticket(client, session_factory)
    admin = await make_user(session_factory, UserRole.ADMIN)
    r = await _scan(client, admin, ticket["qr_code"])
    assert r.status_code == 200 and r.json()["valid"] is True


async def test_seated_ticket_check_in_returns_seat(client, session_factory):
    _, staff, _, _, ticket = await _issued_ticket(client, session_factory, seated=True)
    r = await _scan(client, staff, ticket["qr_code"])
    assert r.status_code == 200 and r.json()["valid"] is True
    assert r.json()["ticket"]["seat"]["row_label"] == "A"


async def test_losing_a_concurrent_scan_race_does_not_admit_twice(client, session_factory, monkeypatch):
    """Another gate scans the same ticket between our read and our claim: we must lose cleanly."""
    _, staff, _, _, ticket = await _issued_ticket(client, session_factory)
    rival = await make_user(session_factory)
    real_authorize = checkin_module._is_staff_or_organizer

    async def rival_wins_the_race(user, event_id, db):
        async with session_factory() as other:
            await other.execute(
                update(Ticket).where(Ticket.qr_code == ticket["qr_code"]).values(status=TicketStatus.USED, checked_in_by=rival.id)
            )
            await other.commit()
        return await real_authorize(user, event_id, db)

    monkeypatch.setattr(checkin_module, "_is_staff_or_organizer", rival_wins_the_race)
    r = await _scan(client, staff, ticket["qr_code"])
    assert r.json()["valid"] is False
    row = await get_row(session_factory, Ticket, __import__("uuid").UUID(ticket["id"]))
    assert row.checked_in_by == rival.id  # the winner's record is untouched


async def test_ticket_lists_and_stats_stay_staff_only(client, session_factory):
    _, staff, attendee, event, _ = await _issued_ticket(client, session_factory)
    for path in (f"/api/v1/checkin/event/{event.id}/stats", f"/api/v1/checkin/event/{event.id}/tickets"):
        assert (await client.get(path, headers=auth(attendee))).status_code == 403
        assert (await client.get(path, headers=auth(staff))).status_code == 200
