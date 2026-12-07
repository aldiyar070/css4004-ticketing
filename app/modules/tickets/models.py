"""Tickets module tables (owner: Aiday): tickets, notifications, audit_log.

Must stay identical to alembic/versions/0003_tickets.py, because the test suite builds the
schema from these models (Base.metadata.create_all) while Docker builds it from the migration.
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

TICKET_STATUSES = ("valid", "used", "void")


def _in(column: str, values: tuple[str, ...]) -> str:
    """Builds the SQL text of a CHECK constraint: status IN ('a','b')."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        CheckConstraint(_in("status", TICKET_STATUSES), name="ck_tickets_status"),
        # UNIQUE order_id: ONE ticket per order. Even if a worker crashes and retries, or two
        # workers meet on the same order, the database refuses a second ticket.
        UniqueConstraint("order_id", name="uq_tickets_order_id"),
        UniqueConstraint("code", name="uq_tickets_code"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False)
    code: Mapped[str] = mapped_column(String(36), nullable=False)  # uuid4, encoded in the QR code
    object_key: Mapped[str] = mapped_column(String(255), nullable=False)  # MinIO path of the PDF
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="valid", server_default="valid")
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Notification(TimestampMixin, Base):
    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_user_id_created_at", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    type: Mapped[str] = mapped_column(String(40), nullable=False)  # ticket_issued, order_refunded
    message: Mapped[str] = mapped_column(String(500), nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))


class AuditLog(TimestampMixin, Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_entity_entity_id", "entity", "entity_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # NULL actor = the system (the background worker did it).
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    action: Mapped[str] = mapped_column(String(50), nullable=False)  # ticket.issued, ticket.used, ticket.voided
    entity: Mapped[str] = mapped_column(String(40), nullable=False)
    entity_id: Mapped[int] = mapped_column(Integer, nullable=False)
    details: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))