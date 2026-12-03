"""orders: venues, events, seats, reservations, orders, idempotency_keys

Revision ID: 0002_orders
Revises: 0001_users_roles
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_orders"
down_revision = "0001_users_roles"
branch_labels = None
depends_on = None


def _created_at() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    op.create_table(
        "venues",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("city", sa.String(80), nullable=False),
        sa.Column("address", sa.String(255), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        _created_at(),
        sa.UniqueConstraint("name", "city", name="uq_venues_name_city"),
    )
    op.create_index("ix_venues_city", "venues", ["city"])

    op.create_table(
        "events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("venue_id", sa.Integer(), sa.ForeignKey("venues.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("organizer_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("category", sa.String(40), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        _created_at(),
        sa.CheckConstraint(
            "category IN ('concert', 'sport', 'standup', 'theatre', 'other')", name="ck_events_category"
        ),
        sa.CheckConstraint("status IN ('draft', 'published', 'cancelled')", name="ck_events_status"),
    )
    op.create_index("ix_events_status_starts_at", "events", ["status", "starts_at"])
    op.create_index("ix_events_venue_id", "events", ["venue_id"])
    op.create_index("ix_events_organizer_id", "events", ["organizer_id"])

    op.create_table(
        "seats",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("section", sa.String(20), nullable=False),
        sa.Column("row_label", sa.String(5), nullable=False),
        sa.Column("seat_number", sa.Integer(), nullable=False),
        sa.Column("price_kzt", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="available"),
        sa.CheckConstraint("seat_number > 0", name="ck_seats_seat_number_positive"),
        sa.CheckConstraint("price_kzt > 0", name="ck_seats_price_positive"),
        sa.CheckConstraint("status IN ('available', 'reserved', 'sold')", name="ck_seats_status"),
        sa.UniqueConstraint("event_id", "section", "row_label", "seat_number", name="uq_seats_position"),
    )
    op.create_index("ix_seats_event_id_status", "seats", ["event_id", "status"])

    op.create_table(
        "reservations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("seat_id", sa.Integer(), sa.ForeignKey("seats.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        _created_at(),
        sa.CheckConstraint(
            "status IN ('active', 'converted', 'expired', 'cancelled')", name="ck_reservations_status"
        ),
    )
    # Partial UNIQUE index: only one ACTIVE reservation per seat (DB-level guard against double holds).
    op.create_index(
        "uq_reservations_seat_active",
        "reservations",
        ["seat_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index("ix_reservations_user_id", "reservations", ["user_id"])

    op.create_table(
        "orders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column(
            "reservation_id",
            sa.Integer(),
            sa.ForeignKey("reservations.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("seat_id", sa.Integer(), sa.ForeignKey("seats.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("amount_kzt", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="paid"),
        _created_at(),
        sa.Column("refunded_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("amount_kzt > 0", name="ck_orders_amount_positive"),
        sa.CheckConstraint("status IN ('paid', 'refunded')", name="ck_orders_status"),
    )
    # Partial UNIQUE index: only one PAID order per seat (a seat is never sold twice).
    op.create_index(
        "uq_orders_seat_paid",
        "orders",
        ["seat_id"],
        unique=True,
        postgresql_where=sa.text("status = 'paid'"),
    )
    op.create_index("ix_orders_user_id", "orders", ["user_id"])

    op.create_table(
        "idempotency_keys",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("endpoint", sa.String(100), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response_code", sa.Integer(), nullable=False),
        sa.Column("response_body", postgresql.JSONB(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("user_id", "key", name="pk_idempotency_keys"),
    )


def downgrade() -> None:
    # Reverse order of creation: tables that reference others are dropped first.
    op.drop_table("idempotency_keys")

    op.drop_index("ix_orders_user_id", table_name="orders")
    op.drop_index("uq_orders_seat_paid", table_name="orders")
    op.drop_table("orders")

    op.drop_index("ix_reservations_user_id", table_name="reservations")
    op.drop_index("uq_reservations_seat_active", table_name="reservations")
    op.drop_table("reservations")

    op.drop_index("ix_seats_event_id_status", table_name="seats")
    op.drop_table("seats")

    op.drop_index("ix_events_organizer_id", table_name="events")
    op.drop_index("ix_events_venue_id", table_name="events")
    op.drop_index("ix_events_status_starts_at", table_name="events")
    op.drop_table("events")

    op.drop_index("ix_venues_city", table_name="venues")
    op.drop_table("venues")
