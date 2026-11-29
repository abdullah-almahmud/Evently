
from sqlalchemy import select

from app.models import (
    Event,
    EventStaff,
    EventStatus,
    LayoutType,
    OrganizerRequest,
    OrganizerRequestStatus,
    TicketTier,
    User,
    UserRole,
    Venue,
    VenueSection,
)
from tests.factories import auth, book, get_row, make_event, make_user, make_venue

API = "/api/v1"


# ── bookings ──────────────────────────────────────────────────────────────────

async def test_booking_payload_bounds(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    buyer = await make_user(session_factory)
    event, (tier,) = await make_event(session_factory, organizer)
    for quantity in (0, -1, 21):
        assert (await book(client, buyer, event, tier, quantity=quantity)).status_code == 422
    empty = await client.post(f"{API}/bookings/", json={"event_id": str(event.id), "items": []}, headers=auth(buyer))
    too_many = await client.post(
        f"{API}/bookings/",
        json={"event_id": str(event.id), "items": [{"tier_id": str(tier.id), "quantity": 1}] * 21},
        headers=auth(buyer),
    )
    assert empty.status_code == too_many.status_code == 422


async def test_per_user_limit_and_stock_are_enforced(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    a, b = await make_user(session_factory), await make_user(session_factory)
    event, (tier,) = await make_event(session_factory, organizer, tiers=[("Scarce", "10.00", 1, 4)])
    assert (await book(client, a, event, tier, quantity=5)).status_code == 400  # over max_per_user
    assert (await book(client, a, event, tier)).status_code == 201
    assert (await book(client, b, event, tier)).status_code == 400  # sold out: no overselling
    assert (await get_row(session_factory, TicketTier, tier.id)).available_quantity == 0


async def test_cancel_restores_stock_exactly_once(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    buyer = await make_user(session_factory)
    event, (tier,) = await make_event(session_factory, organizer, tiers=[("General", "10.00", 5, 4)])
    booking_id = (await book(client, buyer, event, tier, quantity=2)).json()["id"]
    assert (await get_row(session_factory, TicketTier, tier.id)).available_quantity == 3
    first = await client.post(f"{API}/bookings/{booking_id}/cancel", headers=auth(buyer))
    second = await client.post(f"{API}/bookings/{booking_id}/cancel", headers=auth(buyer))
    assert first.status_code == 200 and second.status_code == 400
    assert (await get_row(session_factory, TicketTier, tier.id)).available_quantity == 5


async def test_bookings_are_private_to_owner_organizer_and_admin(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    owner, stranger = await make_user(session_factory), await make_user(session_factory)
    admin = await make_user(session_factory, UserRole.ADMIN)
    event, (tier,) = await make_event(session_factory, organizer)
    booking_id = (await book(client, owner, event, tier)).json()["id"]
    url = f"{API}/bookings/{booking_id}"
    assert (await client.get(url, headers=auth(stranger))).status_code == 403
    assert (await client.post(f"{url}/cancel", headers=auth(stranger))).status_code == 403
    for allowed in (owner, organizer, admin):
        assert (await client.get(url, headers=auth(allowed))).status_code == 200
    assert (await client.get(f"{API}/bookings/event/{event.id}", headers=auth(stranger))).status_code == 403


# ── events ────────────────────────────────────────────────────────────────────

async def test_public_event_responses_hide_organizer_contact_details(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    event, _ = await make_event(session_factory, organizer)
    listing = (await client.get(f"{API}/events/")).json()["items"][0]["organizer"]
    detail = (await client.get(f"{API}/events/{event.id}")).json()["organizer"]
    for exposed in (listing, detail):
        assert exposed["full_name"] == organizer.full_name
        assert exposed["email"] is None
        assert not {"role", "is_active", "username", "created_at"} & set(exposed)
    admin = await make_user(session_factory, UserRole.ADMIN)
    admin_view = (await client.get(f"{API}/admin/events", headers=auth(admin))).json()[0]["organizer"]
    assert admin_view["email"] == organizer.email  # admin console still gets it


async def test_draft_events_are_visible_only_to_their_organizer_and_admins(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    other = await make_user(session_factory)
    admin = await make_user(session_factory, UserRole.ADMIN)
    draft, _ = await make_event(session_factory, organizer, status=EventStatus.DRAFT)
    url = f"{API}/events/{draft.id}"
    assert (await client.get(url)).status_code == 404
    assert (await client.get(url, headers=auth(other))).status_code == 404
    assert (await client.get(url, headers=auth(organizer))).status_code == 200
    assert (await client.get(url, headers=auth(admin))).status_code == 200
    assert (await client.get(f"{API}/events/")).json()["total"] == 0


async def test_organizer_cannot_change_lifecycle_status_through_update(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    draft, _ = await make_event(session_factory, organizer, status=EventStatus.DRAFT, tiers=[])
    r = await client.patch(f"{API}/events/{draft.id}", json={"status": "PUBLISHED", "title": "Renamed"}, headers=auth(organizer))
    assert r.status_code == 200 and r.json()["title"] == "Renamed"
    assert r.json()["status"] == "DRAFT"  # publish requires /publish (which demands a ticket tier)
    assert (await client.post(f"{API}/events/{draft.id}/publish", headers=auth(organizer))).status_code == 400


async def test_cancelled_event_cannot_be_republished(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    event, _ = await make_event(session_factory, organizer, status=EventStatus.CANCELLED)
    assert (await client.post(f"{API}/events/{event.id}/publish", headers=auth(organizer))).status_code == 400
    assert (await get_row(session_factory, Event, event.id)).status == EventStatus.CANCELLED


async def test_event_update_validates_dates_and_nulls(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    event, _ = await make_event(session_factory, organizer)
    backwards = await client.patch(
        f"{API}/events/{event.id}", json={"end_datetime": "2000-01-01T00:00:00+00:00"}, headers=auth(organizer)
    )
    nulled = await client.patch(f"{API}/events/{event.id}", json={"title": None, "start_datetime": None}, headers=auth(organizer))
    assert backwards.status_code == 400
    assert nulled.status_code == 200  # was a database NOT NULL error (500)


async def test_event_urls_and_text_are_bounded(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    body = {"title": "Concert", "start_datetime": "2030-01-01T10:00:00+00:00", "end_datetime": "2030-01-01T12:00:00+00:00"}
    for bad in ({"banner_url": "javascript:alert(1)"}, {"banner_url": "data:text/html,x"}, {"description": "x" * 10001}):
        r = await client.post(f"{API}/events/", json={**body, **bad}, headers=auth(organizer))
        assert r.status_code == 422
    ok = await client.post(f"{API}/events/", json={**body, "banner_url": "https://cdn.example.com/a.png"}, headers=auth(organizer))
    assert ok.status_code == 201


async def test_search_treats_wildcards_literally(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    async with session_factory() as s:
        for title in ("100% Fun Run", "Chess Club"):
            event, _ = await make_event(session_factory, organizer)
            row = await s.get(Event, event.id)
            row.title = title
        await s.commit()
    hits = (await client.get(f"{API}/events/", params={"search": "%"})).json()["items"]
    assert [e["title"] for e in hits] == ["100% Fun Run"]


async def test_rejecting_a_volunteer_revokes_gate_access(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    volunteer = await make_user(session_factory)
    event, _ = await make_event(session_factory, organizer)
    applied = await client.post(
        f"{API}/events/{event.id}/volunteer-apply", json={"motivation": "I can help"}, headers=auth(volunteer)
    )
    app_id = applied.json()["id"]
    review = f"{API}/events/{event.id}/volunteer-applications/{app_id}/review"
    stats = f"{API}/checkin/event/{event.id}/stats"
    await client.post(review, json={"status": "APPROVED"}, headers=auth(organizer))
    assert (await client.get(stats, headers=auth(volunteer))).status_code == 200
    await client.post(review, json={"status": "REJECTED"}, headers=auth(organizer))
    assert (await client.get(stats, headers=auth(volunteer))).status_code == 403
    async with session_factory() as s:
        assert (await s.execute(select(EventStaff))).scalars().first() is None


async def test_volunteer_motivation_is_bounded(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    volunteer = await make_user(session_factory)
    event, _ = await make_event(session_factory, organizer)
    r = await client.post(f"{API}/events/{event.id}/volunteer-apply", json={"motivation": "x" * 2001}, headers=auth(volunteer))
    assert r.status_code == 422


# ── venues ────────────────────────────────────────────────────────────────────

async def test_only_the_creator_or_an_admin_can_modify_a_venue(client, session_factory):
    owner = await make_user(session_factory, UserRole.ORGANIZER)
    rival = await make_user(session_factory, UserRole.ORGANIZER)
    admin = await make_user(session_factory, UserRole.ADMIN)
    venue = await make_venue(session_factory, owner, LayoutType.SEATED, sections=[(2, 5)])
    section_id = (await client.get(f"{API}/venues/{venue.id}", headers=auth(owner))).json()["sections"][0]["id"]

    assert (await client.patch(f"{API}/venues/{venue.id}", json={"name": "Hijacked"}, headers=auth(rival))).status_code == 403
    assert (await client.post(f"{API}/venues/{venue.id}/sections", json={"name": "X", "rows": 1, "seats_per_row": 1}, headers=auth(rival))).status_code == 403
    assert (await client.delete(f"{API}/venues/{venue.id}/sections/{section_id}", headers=auth(rival))).status_code == 403
    assert (await get_row(session_factory, Venue, venue.id)).name != "Hijacked"

    assert (await client.patch(f"{API}/venues/{venue.id}", json={"name": "Renamed"}, headers=auth(owner))).status_code == 200
    assert (await client.patch(f"{API}/venues/{venue.id}", json={"name": "By admin"}, headers=auth(admin))).status_code == 200


async def test_section_with_generated_seats_cannot_be_deleted(client, session_factory):
    owner = await make_user(session_factory, UserRole.ORGANIZER)
    venue = await make_venue(session_factory, owner, LayoutType.SEATED, sections=[(2, 5)])
    created = await client.post(
        f"{API}/events/",
        json={
            "title": "Seated show",
            "venue_id": str(venue.id),
            "is_seated": True,
            "start_datetime": "2030-01-01T10:00:00+00:00",
            "end_datetime": "2030-01-01T12:00:00+00:00",
            "ticket_tiers": [{"name": "GA", "price": "0", "total_quantity": 10, "max_per_user": 2}],
        },
        headers=auth(owner),
    )
    assert created.status_code == 201, created.text
    async with session_factory() as s:
        section = (await s.execute(select(VenueSection).where(VenueSection.venue_id == venue.id))).scalars().one()
    r = await client.delete(f"{API}/venues/{venue.id}/sections/{section.id}", headers=auth(owner))
    assert r.status_code == 400  # would have cascaded away every event seat, including booked ones
    # and the layout can't be flipped under a live event either
    flip = await client.patch(f"{API}/venues/{venue.id}", json={"layout_type": "GENERAL_ADMISSION"}, headers=auth(owner))
    assert flip.status_code == 400


# ── admin ─────────────────────────────────────────────────────────────────────

async def test_admin_routes_reject_non_admins(client, session_factory):
    organizer = await make_user(session_factory, UserRole.ORGANIZER)
    attendee = await make_user(session_factory)
    for user in (organizer, attendee):
        for path in ("/admin/overview", "/admin/users", "/admin/events", "/admin/organizer-requests"):
            assert (await client.get(f"{API}{path}", headers=auth(user))).status_code == 403
    assert (await client.get(f"{API}/admin/overview")).status_code == 401


async def test_approving_organizer_request_never_demotes_an_admin(client, session_factory):
    admin = await make_user(session_factory, UserRole.ADMIN)
    promoted_admin = await make_user(session_factory, UserRole.ADMIN)
    attendee = await make_user(session_factory)
    async with session_factory() as s:
        stale = OrganizerRequest(user_id=promoted_admin.id, reason="old request", status=OrganizerRequestStatus.PENDING)
        fresh = OrganizerRequest(user_id=attendee.id, reason="please make me organizer", status=OrganizerRequestStatus.PENDING)
        s.add_all([stale, fresh])
        await s.commit()
    for req in (stale, fresh):
        r = await client.put(f"{API}/admin/organizer-requests/{req.id}", json={"status": "APPROVED"}, headers=auth(admin))
        assert r.status_code == 200
    assert (await get_row(session_factory, User, promoted_admin.id)).role == UserRole.ADMIN
    assert (await get_row(session_factory, User, attendee.id)).role == UserRole.ORGANIZER


async def test_profile_avatar_url_must_be_http_or_https(client, session_factory):
    user = await make_user(session_factory)
    bad = await client.patch(f"{API}/users/me", json={"avatar_url": "javascript:alert(1)"}, headers=auth(user))
    good = await client.patch(f"{API}/users/me", json={"avatar_url": "https://cdn.example.com/me.png"}, headers=auth(user))
    assert bad.status_code == 422 and good.status_code == 200
