"""Business logic of the orders module (owner: Zhalaladin).

* Pure functions at the top (no database) are unit-tested directly.
* Seat-changing operations follow CONTRACT.md 3.3:
  - every seat change starts with `SELECT ... FROM seats WHERE id = :id FOR UPDATE` (row lock);
  - locks are always taken in the same order (user -> seat -> reservation/order) so two
    transactions can never wait for each other in a circle (no deadlocks);
  - the partial UNIQUE indexes in the database are the second line of defence.
* Reservations and orders run inside `run_idempotent()`, which owns the transaction:
  the business change and the stored Idempotency-Key response are committed together, or
  everything (including the key) is rolled back.
"""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from string import ascii_uppercase

from fastapi import HTTPException, status
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.modules.auth.models import User
from app.modules.orders.models import Event, IdempotencyKey, Order, Reservation, Seat, Venue
from app.modules.orders.schemas import EventIn, EventOut, OrderOut, ReservationOut, SectionIn, VenueIn

RESERVATION_TTL = timedelta(minutes=10)
MAX_ACTIVE_RESERVATIONS = 4
REFUND_DEADLINE = timedelta(hours=24)

# Which event status changes are allowed (anything else -> 400).
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"published", "cancelled"},
    "published": {"cancelled"},
    "cancelled": set(),
}


# ---------- pure logic (unit-tested without a database) ----------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def can_transition(current: str, new: str) -> bool:
    return new in ALLOWED_TRANSITIONS.get(current, set())


def refund_allowed(starts_at: datetime, now: datetime) -> bool:
    """A paid order can be refunded only until 24 hours before the event starts."""
    return now <= starts_at - REFUND_DEADLINE


def generate_seats(sections: list[SectionIn]) -> list[dict]:
    """Section -> rows A, B, C... -> seats 1..N. Returns plain dicts ready for a bulk INSERT."""
    return [
        {"section": s.name, "row_label": ascii_uppercase[r], "seat_number": n, "price_kzt": s.price_kzt}
        for s in sections
        for r in range(s.rows)
        for n in range(1, s.seats_per_row + 1)
    ]


def request_hash(body: dict) -> str:
    """sha256 of the canonical JSON body (sorted keys, no spaces), so {"a":1,"b":2} == {"b":2,"a":1}."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def is_owner_or_admin(user: User | None, event: Event) -> bool:
    return user is not None and (user.role.name == "admin" or user.id == event.organizer_id)


def _escape_like(text: str) -> str:
    """User text inside ILIKE must not act as a wildcard: '%' and '_' are matched literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ---------- venues ----------

def create_venue(db: Session, body: VenueIn, user: User) -> Venue:
    venue = Venue(name=body.name, city=body.city, address=body.address, created_by=user.id)
    db.add(venue)
    try:
        db.commit()
    except IntegrityError:
        # UNIQUE (name, city) is the source of truth, also for two parallel requests.
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Venue with this name already exists in this city")
    db.refresh(venue)
    return venue


def list_venues(db: Session, city: str | None) -> list[Venue]:
    stmt = select(Venue).order_by(Venue.name, Venue.id)
    if city:
        stmt = stmt.where(func.lower(Venue.city) == city.strip().lower())
    return list(db.scalars(stmt))


# ---------- events ----------

def _seat_stats():
    """Per event: total seats, available seats, cheapest price (one GROUP BY, no N+1 queries)."""
    return (
        select(
            Seat.event_id.label("event_id"),
            func.count().label("total"),
            func.count().filter(Seat.status == "available").label("available"),
            func.min(Seat.price_kzt).label("min_price"),
        )
        .group_by(Seat.event_id)
        .subquery()
    )


def create_event(db: Session, body: EventIn, user: User) -> EventOut:
    if db.get(Venue, body.venue_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Venue not found")
    event = Event(
        venue_id=body.venue_id,
        organizer_id=user.id,
        title=body.title,
        description=body.description,
        category=body.category,
        starts_at=body.starts_at,
        status="draft",
    )
    db.add(event)
    db.flush()  # get event.id
    seats = generate_seats(body.sections)
    # One bulk INSERT for all seats (up to 26 rows x 50 seats per section) in the same transaction:
    # the event and its seats are created together or not at all.
    db.execute(insert(Seat), [{**s, "event_id": event.id} for s in seats])
    db.commit()
    db.refresh(event)
    min_price = min(s.price_kzt for s in body.sections)
    return EventOut.build(event, total=len(seats), available=len(seats), min_price=min_price)


def list_events(
    db: Session,
    city: str | None,
    category: str | None,
    date_from: datetime | None,
    date_to: datetime | None,
    q: str | None,
    limit: int,
    offset: int,
) -> list[EventOut]:
    stats = _seat_stats()
    stmt = (
        select(Event, stats.c.total, stats.c.available, stats.c.min_price)
        .join(Venue, Venue.id == Event.venue_id)
        .outerjoin(stats, stats.c.event_id == Event.id)
        .where(Event.status == "published")
        .order_by(Event.starts_at, Event.id)
        .limit(limit)
        .offset(offset)
    )
    if city:
        stmt = stmt.where(func.lower(Venue.city) == city.strip().lower())
    if category:
        stmt = stmt.where(Event.category == category)
    if date_from:
        stmt = stmt.where(Event.starts_at >= date_from)
    if date_to:
        stmt = stmt.where(Event.starts_at <= date_to)
    if q:
        stmt = stmt.where(Event.title.ilike(f"%{_escape_like(q.strip())}%", escape="\\"))
    return [EventOut.build(e, total, available, min_price) for e, total, available, min_price in db.execute(stmt)]


def get_visible_event(db: Session, event_id: int, user: User | None) -> Event:
    """Draft events are hidden (404, not 403) from everyone except their organizer and admins."""
    event = db.get(Event, event_id)
    if event is None or (event.status == "draft" and not is_owner_or_admin(user, event)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    return event


def event_detail(db: Session, event: Event) -> EventOut:
    stats = _seat_stats()
    row = db.execute(
        select(stats.c.total, stats.c.available, stats.c.min_price).where(stats.c.event_id == event.id)
    ).first()
    return EventOut.build(event, *row) if row else EventOut.build(event)


def change_event_status(db: Session, event_id: int, new_status: str, user: User) -> Event:
    event = db.scalar(select(Event).where(Event.id == event_id).with_for_update())
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    if not is_owner_or_admin(user, event):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the event's organizer or an admin can do this")
    if not can_transition(event.status, new_status):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Cannot change status from {event.status} to {new_status}")
    event.status = new_status
    db.commit()
    db.refresh(event)
    return event


def list_seats(db: Session, event: Event, seat_status: str | None) -> list[Seat]:
    stmt = select(Seat).where(Seat.event_id == event.id).order_by(Seat.section, Seat.row_label, Seat.seat_number)
    if seat_status:
        stmt = stmt.where(Seat.status == seat_status)
    return list(db.scalars(stmt))


# ---------- idempotency (CONTRACT.md 3.3) ----------

def run_idempotent(
    db: Session,
    user_id: int,
    key: str | None,
    endpoint: str,
    body: dict,
    operation: Callable[[], tuple[int, dict]],
) -> tuple[int, dict]:
    """Runs `operation` at most once per (user, Idempotency-Key) and returns (status_code, json_body)."""
    if key is None or not 1 <= len(key) <= 64:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Idempotency-Key header is required (1-64 characters)")
    req_hash = request_hash(body)

    try:
        # Step 1: claim the key. If another transaction is using the same key right now,
        # PostgreSQL makes this INSERT WAIT until that transaction commits or rolls back.
        claimed = db.scalar(
            pg_insert(IdempotencyKey)
            .values(user_id=user_id, key=key, endpoint=endpoint, request_hash=req_hash,
                    response_code=0, response_body={})
            .on_conflict_do_nothing(index_elements=["user_id", "key"])
            .returning(IdempotencyKey.key)
        )

        if claimed is None:
            # Step 2a: the key was already used -> replay the stored response, do NOT run the operation again.
            stored = db.execute(
                select(IdempotencyKey.endpoint, IdempotencyKey.request_hash,
                       IdempotencyKey.response_code, IdempotencyKey.response_body)
                .where(IdempotencyKey.user_id == user_id, IdempotencyKey.key == key)
            ).one()
            db.rollback()  # nothing to save, just end the transaction
            if stored.endpoint != endpoint or stored.request_hash != req_hash:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Idempotency-Key reused with a different body")
            return stored.response_code, stored.response_body

        # Step 2b: first time we see this key -> do the business operation in the SAME transaction.
        code, response = operation()
        db.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.user_id == user_id, IdempotencyKey.key == key)
            .values(response_code=code, response_body=response)
        )
        db.commit()  # business change + stored response are saved atomically
        return code, response

    except HTTPException:
        # Business error (400/403/404/409): roll back everything, including the key, so the client may retry.
        db.rollback()
        raise
    except IntegrityError:
        # A partial UNIQUE index fired (second line of defence under the row lock).
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Seat is already reserved or sold")
    except Exception:
        db.rollback()
        raise


# ---------- reservations ----------

def _lock_seat(db: Session, seat_id: int) -> Seat | None:
    # SELECT ... FOR UPDATE: a second transaction that wants the same seat waits here until we finish.
    return db.scalar(select(Seat).where(Seat.id == seat_id).with_for_update())


def reserve_seat(db: Session, user: User, seat_id: int) -> tuple[int, dict]:
    now = utcnow()

    # Lock this user's row first: parallel requests of ONE user run one after another,
    # so the "max 4 active reservations" rule cannot be bypassed by sending 10 requests at once.
    # FOR NO KEY UPDATE (key_share=True), not FOR UPDATE: the INSERT into idempotency_keys above already
    # took FOR KEY SHARE on this row (foreign key check). FOR UPDATE conflicts with another request's
    # KEY SHARE -> two requests of one user waited for each other -> deadlock. NO KEY UPDATE does not
    # conflict with KEY SHARE, but two NO KEY UPDATE locks still conflict, so requests stay serialized.
    db.execute(select(User.id).where(User.id == user.id).with_for_update(key_share=True))
    active = db.scalar(
        select(func.count())
        .select_from(Reservation)
        .where(Reservation.user_id == user.id, Reservation.status == "active", Reservation.expires_at > now)
    )
    if active >= MAX_ACTIVE_RESERVATIONS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"At most {MAX_ACTIVE_RESERVATIONS} active reservations per user")

    # 1. Row lock on the seat.
    seat = _lock_seat(db, seat_id)
    if seat is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Seat not found")
    event = db.get(Event, seat.event_id)
    if event.status != "published" or event.starts_at <= now:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Event is not open for sale")

    # 2. Lazy expiry: a hold older than 10 minutes is released by the next buyer (no cron job needed).
    if seat.status == "reserved":
        holder = db.scalar(
            select(Reservation).where(Reservation.seat_id == seat.id, Reservation.status == "active").with_for_update()
        )
        if holder is None or holder.expires_at <= now:
            if holder is not None:
                holder.status = "expired"
            seat.status = "available"
            db.flush()  # write 'expired' BEFORE inserting the new active row (partial unique index)

    # 3. Still not available -> somebody else holds or bought it.
    if seat.status != "available":
        raise HTTPException(status.HTTP_409_CONFLICT, "Seat is not available")

    # 4. Hold the seat.
    reservation = Reservation(seat_id=seat.id, user_id=user.id, status="active", expires_at=now + RESERVATION_TTL)
    seat.status = "reserved"
    db.add(reservation)
    db.flush()  # a duplicate active hold would raise IntegrityError here -> 409
    return status.HTTP_201_CREATED, jsonable_encoder(ReservationOut.model_validate(reservation))


def _get_own(db: Session, model, obj_id: int, user: User, name: str):
    obj = db.get(model, obj_id)
    if obj is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{name} not found")
    if obj.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"This {name.lower()} belongs to another user")
    return obj


def _relock(db: Session, model, obj_id: int):
    """Re-read a row with FOR UPDATE (after the seat lock, keeping the lock order seat -> reservation/order)."""
    return db.scalar(
        select(model).where(model.id == obj_id).with_for_update().execution_options(populate_existing=True)
    )


def cancel_reservation(db: Session, user: User, reservation_id: int) -> Reservation:
    reservation = _get_own(db, Reservation, reservation_id, user, "Reservation")
    seat = _lock_seat(db, reservation.seat_id)
    reservation = _relock(db, Reservation, reservation_id)
    if reservation.status != "active":
        message = f"Reservation is {reservation.status}, not active"
        db.rollback()  # release the locks
        raise HTTPException(status.HTTP_400_BAD_REQUEST, message)
    reservation.status = "cancelled"
    if seat.status == "reserved":
        seat.status = "available"
    db.commit()
    return reservation


# ---------- orders ----------

def create_order(db: Session, user: User, reservation_id: int) -> tuple[int, dict]:
    now = utcnow()
    reservation = _get_own(db, Reservation, reservation_id, user, "Reservation")
    seat = _lock_seat(db, reservation.seat_id)
    reservation = _relock(db, Reservation, reservation_id)  # re-check under the lock
    if reservation.status != "active":
        raise HTTPException(status.HTTP_409_CONFLICT, f"Reservation is {reservation.status}, not active")
    if reservation.expires_at <= now:
        raise HTTPException(status.HTTP_409_CONFLICT, "Reservation expired")

    # Payment is simulated: creating the order = successful payment.
    reservation.status = "converted"
    seat.status = "sold"
    order = Order(user_id=user.id, reservation_id=reservation.id, seat_id=seat.id,
                  amount_kzt=seat.price_kzt, status="paid")
    db.add(order)
    db.flush()  # a second paid order for this seat would raise IntegrityError here -> 409
    db.refresh(order)  # load created_at set by the database
    return status.HTTP_201_CREATED, jsonable_encoder(OrderOut.model_validate(order))


def list_my_orders(db: Session, user: User) -> list[Order]:
    stmt = select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc(), Order.id.desc())
    return list(db.scalars(stmt))


def cancel_order(db: Session, user: User, order_id: int) -> Order:
    now = utcnow()
    order = _get_own(db, Order, order_id, user, "Order")
    seat = _lock_seat(db, order.seat_id)
    order = _relock(db, Order, order_id)
    try:
        if order.status != "paid":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Order is already refunded")
        event = db.get(Event, seat.event_id)
        if not refund_allowed(event.starts_at, now):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Refunds are allowed only until 24 hours before the event")
    except HTTPException:
        db.rollback()  # release the locks
        raise
    order.status = "refunded"
    order.refunded_at = now
    seat.status = "available"  # the seat can be sold again (partial index only counts 'paid' orders)
    db.commit()
    return order
