"""Small helpers that insert rows directly so tests start from a known state."""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Iterable, Optional, Tuple

from app.core.security import create_access_token, get_password_hash
from app.models import (
    Event,
    EventStaff,
    EventStatus,
    LayoutType,
    Seat,
    StaffRole,
    TicketTier,
    User,
    UserRole,
    Venue,
    VenueSection,
)

PASSWORD = "Password123!"
_PASSWORD_HASH = get_password_hash(PASSWORD)  # hashed once: bcrypt is deliberately slow


def auth(user: User) -> dict:
    token = create_access_token({"sub": str(user.id), "role": user.role.value})
    return {"Authorization": f"Bearer {token}"}


async def make_user(sf, role: UserRole = UserRole.ATTENDEE, is_active: bool = True) -> User:
    tag = uuid.uuid4().hex[:8]
    async with sf() as s:
        user = User(
            email=f"u{tag}@example.com",
            username=f"u{tag}",
            hashed_password=_PASSWORD_HASH,
            full_name=f"User {tag}",
            role=role,
            is_active=is_active,
        )
        s.add(user)
        await s.commit()
    return user


async def make_venue(
    sf, creator: User, layout: LayoutType = LayoutType.GENERAL_ADMISSION, sections: Iterable[Tuple[int, int]] = ()
) -> Venue:
    async with sf() as s:
        venue = Venue(
            name=f"Venue {uuid.uuid4().hex[:6]}",
            address="1 Campus Road",
            city="Dhaka",
            total_capacity=100,
            layout_type=layout,
            created_by=creator.id,
        )
        s.add(venue)
        await s.flush()
        for i, (rows, per_row) in enumerate(sections):
            s.add(VenueSection(venue_id=venue.id, name=f"S{i}", rows=rows, seats_per_row=per_row))
        await s.commit()
    return venue


async def make_event(
    sf,
    organizer: User,
    *,
    status: EventStatus = EventStatus.PUBLISHED,
    tiers: Iterable[Tuple[str, str, int, int]] = (("General", "100.00", 10, 4),),
    venue: Optional[Venue] = None,
    seated: bool = False,
) -> Tuple[Event, list]:
    """tiers: (name, price, quantity, max_per_user)."""
    now = datetime.now(timezone.utc)
    async with sf() as s:
        event = Event(
            title=f"Event {uuid.uuid4().hex[:6]}",
            organizer_id=organizer.id,
            venue_id=venue.id if venue else None,
            start_datetime=now + timedelta(days=7),
            end_datetime=now + timedelta(days=7, hours=3),
            status=status,
            is_seated=seated,
            seat_hold_enabled=False,
        )
        s.add(event)
        await s.flush()
        made = []
        for name, price, quantity, per_user in tiers:
            tier = TicketTier(
                event_id=event.id,
                name=name,
                price=Decimal(price),
                total_quantity=quantity,
                available_quantity=quantity,
                max_per_user=per_user,
                is_active=True,
            )
            s.add(tier)
            made.append(tier)
        await s.commit()
    return event, made


async def make_seat(sf, event: Event, tier: TicketTier, section: VenueSection, row: str = "A", number: int = 1) -> Seat:
    async with sf() as s:
        seat = Seat(section_id=section.id, event_id=event.id, tier_id=tier.id, row_label=row, seat_number=number)
        s.add(seat)
        await s.commit()
    return seat


async def make_staff(sf, event: Event, user: User, assigned_by: User) -> None:
    async with sf() as s:
        s.add(EventStaff(user_id=user.id, event_id=event.id, role=StaffRole.GATE_STAFF, assigned_by=assigned_by.id))
        await s.commit()


async def get_row(sf, model, pk):
    async with sf() as s:
        return await s.get(model, pk)


async def book(client, user: User, event: Event, tier: TicketTier, quantity: int = 1, seat_id=None):
    item = {"tier_id": str(tier.id), "quantity": quantity}
    if seat_id:
        item["seat_id"] = str(seat_id)
    return await client.post(
        "/api/v1/bookings/", json={"event_id": str(event.id), "items": [item]}, headers=auth(user)
    )
