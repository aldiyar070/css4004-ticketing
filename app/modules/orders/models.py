"""Orders module tables (owner: Zhalaladin): venues, events, seats, reservations, orders, idempotency_keys.

Must stay identical to alembic/versions/0002_orders.py, because the test suite builds the
schema from these models (Base.metadata.create_all) while Docker builds it from the migration.
"""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

EVENT_CATEGORIES = ("concert", "sport", "standup", "theatre", "other")
EVENT_STATUSES = ("draft", "published", "cancelled")
SEAT_STATUSES = ("available", "reserved", "sold")
RESERVATION_STATUSES = ("active", "converted", "expired", "cancelled")
ORDER_STATUSES = ("paid", "refunded")


def _in(column: str, values: tuple[str, ...]) -> str:
    """Builds the SQL text of a CHECK constraint: status IN ('a','b')."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Venue(TimestampMixin, Base):
    __tablename__ = "venues"
    __table_args__ = (
        UniqueConstraint("name", "city", name="uq_venues_name_city"),
        Index("ix_venues_city", "city"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    city: Mapped[str] = mapped_column(String(80), nullable=False)
    address: Mapped[str] = mapped_column(String(255), nullable=False)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)


class Event(TimestampMixin, Base):
    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint(_in("category", EVENT_CATEGORIES), name="ck_events_category"),
        CheckConstraint(_in("status", EVENT_STATUSES), name="ck_events_status"),
        Index("ix_events_status_starts_at", "status", "starts_at"),
        Index("ix_events_venue_id", "venue_id"),
        Index("ix_events_organizer_id", "organizer_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    venue_id: Mapped[int] = mapped_column(ForeignKey("venues.id", ondelete="RESTRICT"), nullable=False)
    organizer_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str] = mapped_column(String(40), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft", server_default="draft")


class Seat(Base):
    __tablename__ = "seats"
    __table_args__ = (
        CheckConstraint("seat_number > 0", name="ck_seats_seat_number_positive"),
        CheckConstraint("price_kzt > 0", name="ck_seats_price_positive"),
        CheckConstraint(_in("status", SEAT_STATUSES), name="ck_seats_status"),
        UniqueConstraint("event_id", "section", "row_label", "seat_number", name="uq_seats_position"),
        Index("ix_seats_event_id_status", "event_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), nullable=False)
    section: Mapped[str] = mapped_column(String(20), nullable=False)
    row_label: Mapped[str] = mapped_column(String(5), nullable=False)
    seat_number: Mapped[int] = mapped_column(Integer, nullable=False)
    price_kzt: Mapped[int] = mapped_column(Integer, nullable=False)  # money = whole tenge, never float
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="available", server_default="available")


class Reservation(TimestampMixin, Base):
    __tablename__ = "reservations"
    __table_args__ = (
        CheckConstraint(_in("status", RESERVATION_STATUSES), name="ck_reservations_status"),
        # Partial UNIQUE index: at most ONE active hold per seat, enforced by PostgreSQL itself.
        # Old expired/cancelled/converted rows for the same seat are allowed (they are history).
        Index(
            "uq_reservations_seat_active",
            "seat_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_reservations_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    seat_id: Mapped[int] = mapped_column(ForeignKey("seats.id", ondelete="RESTRICT"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Order(TimestampMixin, Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("amount_kzt > 0", name="ck_orders_amount_positive"),
        CheckConstraint(_in("status", ORDER_STATUSES), name="ck_orders_status"),
        # Partial UNIQUE index: a seat can have only ONE paid order -> a seat is never sold twice.
        # After a refund the seat may be sold again (the refunded order no longer counts).
        Index(
            "uq_orders_seat_paid",
            "seat_id",
            unique=True,
            postgresql_where=text("status = 'paid'"),
        ),
        Index("ix_orders_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    # UNIQUE: one reservation can be turned into an order only once.
    reservation_id: Mapped[int] = mapped_column(
        ForeignKey("reservations.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    seat_id: Mapped[int] = mapped_column(ForeignKey("seats.id", ondelete="RESTRICT"), nullable=False)
    amount_kzt: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="paid", server_default="paid")
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IdempotencyKey(TimestampMixin, Base):
    """Remembers the response for (user, Idempotency-Key) so a retried request is not executed twice."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (PrimaryKeyConstraint("user_id", "key", name="pk_idempotency_keys"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(100), nullable=False)  # e.g. "POST /api/v1/orders"
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # sha256 hex of the JSON body
    response_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response_body: Mapped[dict] = mapped_column(JSONB, nullable=False)
