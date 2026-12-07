"""Business logic of the tickets module (owner: Aiday): endpoints #13-18 of CONTRACT.md 4.3.

* Pure functions at the top (no database) are unit-tested directly.
* Ticket verification at the door (CONTRACT.md 4.3 #15) locks ONLY the ticket row:
  `SELECT ... FROM tickets WHERE code = :code FOR UPDATE`. A second scan of the same code waits on
  that lock, then sees status 'used' -> 409. Exactly one scan wins.
  It never locks `users` rows, so it cannot recreate the deadlock from docs/lld-orders.md section 6
  (the audit_log INSERT takes only FOR KEY SHARE on the user row, which conflicts with nothing we use).
* Admin stats are cached in Redis for 30 s (eventual consistency, the "EL" part of PACELC).
  If Redis is down, stats are computed from PostgreSQL directly: a cache must never break the API.
* MinIO and Redis are FastAPI dependencies (`get_storage`, `get_redis`), so tests can replace them.
"""

import json
import logging
from datetime import datetime, timezone
from functools import lru_cache

import redis
from fastapi import HTTPException, status
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.modules.auth.models import User
from app.modules.orders.models import Event, Order, Seat
from app.modules.tickets.models import AuditLog, Notification, Ticket
from app.modules.tickets.schemas import EventStats, StatsOut

log = logging.getLogger(__name__)

STATS_CACHE_KEY = "cache:admin:stats"
STATS_CACHE_TTL_SECONDS = 30


# ---------- infrastructure dependencies (replaced in tests) ----------

@lru_cache
def get_storage():
    """One MinIO client per process (it keeps its own HTTP connection pool)."""
    from app.worker import MinioStorage

    return MinioStorage()


@lru_cache
def get_redis() -> redis.Redis:
    # Short timeouts: if Redis is down, the admin waits at most ~0.5 s and gets uncached numbers.
    return redis.Redis.from_url(settings.redis_url, socket_timeout=0.5, socket_connect_timeout=0.5)


# ---------- pure logic (unit-tested without a database) ----------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def verify_error(ticket_status: str, order_status: str) -> tuple[int, str] | None:
    """Status rules for scanning a ticket at the door. None = the ticket may be used now.

    A refunded order counts as void even before the worker has marked its ticket 'void'
    (the worker runs every 2 s), so a refunded ticket can never get in during that window.
    """
    if ticket_status == "used":
        return status.HTTP_409_CONFLICT, "Ticket has already been used"
    if ticket_status == "void" or order_status == "refunded":
        return status.HTTP_400_BAD_REQUEST, "Ticket is void (order refunded)"
    return None


# ---------- tickets (#13-15) ----------

def list_my_tickets(db: Session, user: User) -> list[Ticket]:
    """A ticket belongs to whoever owns its order (tickets has no user_id, CONTRACT.md 4.3 #13)."""
    stmt = (
        select(Ticket)
        .join(Order, Order.id == Ticket.order_id)
        .where(Order.user_id == user.id)
        .order_by(Ticket.issued_at.desc(), Ticket.id.desc())
    )
    return list(db.scalars(stmt))


def get_own_ticket(db: Session, user: User, ticket_id: int) -> Ticket:
    row = db.execute(
        select(Ticket, Order.user_id).join(Order, Order.id == Ticket.order_id).where(Ticket.id == ticket_id)
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ticket not found")
    ticket, owner_id = row
    if owner_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This ticket belongs to another user")
    return ticket


def download_ticket_pdf(storage, ticket: Ticket) -> bytes:
    try:
        return storage.get_pdf(ticket.object_key)
    except Exception:
        # MinIO down or the object is missing: tell the client to retry later instead of a raw 500.
        log.exception("could not read %s from MinIO", ticket.object_key)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Ticket file is temporarily unavailable")


def verify_ticket(db: Session, user: User, code: str) -> Ticket:
    # Row lock on the ticket: a parallel scan of the same code WAITS here until we commit,
    # then reads the fresh row (status 'used') and gets 409.
    ticket = db.scalar(select(Ticket).where(Ticket.code == code).with_for_update())
    if ticket is None:
        db.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ticket not found")
    order_status = db.scalar(select(Order.status).where(Order.id == ticket.order_id))  # plain read, no lock
    error = verify_error(ticket.status, order_status)
    if error is not None:
        db.rollback()  # release the row lock
        raise HTTPException(*error)

    ticket.status = "used"
    ticket.used_at = utcnow()
    db.add(AuditLog(actor_id=user.id, action="ticket.used", entity="ticket", entity_id=ticket.id,
                    details={"order_id": ticket.order_id, "code": ticket.code}))
    db.commit()  # status change + audit row are saved together
    return ticket


# ---------- notifications (#16) ----------

def list_my_notifications(db: Session, user: User) -> list[Notification]:
    stmt = (
        select(Notification)
        .where(Notification.user_id == user.id)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
    )
    return list(db.scalars(stmt))


def mark_notification_read(db: Session, user: User, notification_id: int) -> Notification:
    notification = db.get(Notification, notification_id)
    if notification is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Notification not found")
    if notification.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This notification belongs to another user")
    notification.is_read = True  # marking twice is harmless (idempotent)
    db.commit()
    return notification


# ---------- admin stats (#17) ----------

def compute_stats(db: Session) -> list[EventStats]:
    """Per event: seats total / sold / reserved and revenue. Two GROUP BY subqueries, no N+1 queries."""
    seats = (
        select(
            Seat.event_id.label("event_id"),
            func.count().label("total"),
            func.count().filter(Seat.status == "sold").label("sold"),
            func.count().filter(Seat.status == "reserved").label("reserved"),
        )
        .group_by(Seat.event_id)
        .subquery()
    )
    revenue = (
        select(Seat.event_id.label("event_id"), func.sum(Order.amount_kzt).label("revenue"))
        .join(Seat, Seat.id == Order.seat_id)
        .where(Order.status == "paid")
        .group_by(Seat.event_id)
        .subquery()
    )
    stmt = (
        select(
            Event.id,
            Event.title,
            Event.status,
            func.coalesce(seats.c.total, 0),
            func.coalesce(seats.c.sold, 0),
            func.coalesce(seats.c.reserved, 0),
            func.coalesce(revenue.c.revenue, 0),
        )
        .outerjoin(seats, seats.c.event_id == Event.id)
        .outerjoin(revenue, revenue.c.event_id == Event.id)
        .order_by(Event.id)
    )
    return [
        EventStats(event_id=eid, title=title, status=st, seats_total=total, seats_sold=sold,
                   seats_reserved=reserved, revenue_kzt=rev)
        for eid, title, st, total, sold, reserved, rev in db.execute(stmt)
    ]


def get_stats(db: Session, cache: redis.Redis) -> StatsOut:
    """Cache-aside: try Redis first; on a miss compute from PostgreSQL and store for 30 s."""
    redis_ok = True
    try:
        raw = cache.get(STATS_CACHE_KEY)
    except redis.RedisError:
        log.warning("Redis is unavailable, computing admin stats without cache")
        raw, redis_ok = None, False

    if raw is not None:
        return StatsOut(cached=True, **json.loads(raw))

    data = {"generated_at": utcnow(), "events": compute_stats(db)}
    if redis_ok:
        try:
            cache.set(STATS_CACHE_KEY, json.dumps(jsonable_encoder(data)), ex=STATS_CACHE_TTL_SECONDS)
        except redis.RedisError:
            log.warning("Redis is unavailable, admin stats not cached")
    return StatsOut(cached=False, **data)


# ---------- audit log (#18) ----------

def list_audit_log(db: Session, entity: str | None, limit: int) -> list[AuditLog]:
    stmt = select(AuditLog).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit)
    if entity:
        stmt = stmt.where(AuditLog.entity == entity)
    return list(db.scalars(stmt))
