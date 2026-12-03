"""HTTP endpoints #1-12 of the orders module (CONTRACT.md 3.2). Thin layer: validation + roles, logic in service.py."""

from datetime import datetime

from fastapi import APIRouter, Depends, Header, Query, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.core.deps import bearer, get_current_user, require_roles
from app.db.session import get_db
from app.modules.auth.models import User
from app.modules.orders import service
from app.modules.orders.schemas import (
    Category,
    EventIn,
    EventOut,
    EventStatusIn,
    OrderIn,
    OrderOut,
    ReservationIn,
    ReservationOut,
    SeatOut,
    SeatStatus,
    VenueIn,
    VenueOut,
)

router = APIRouter(prefix="/api/v1", tags=["orders"])

organizer_or_admin = require_roles("organizer", "admin")
buyer_only = require_roles("buyer")


def get_optional_user(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> User | None:
    """Public endpoints: anonymous is fine, but a token (if sent) must be valid."""
    if creds is None:
        return None
    return get_current_user(creds, db)


# ---------- venues ----------

@router.post("/venues", response_model=VenueOut, status_code=status.HTTP_201_CREATED, tags=["venues"])  # 1
def create_venue(body: VenueIn, user: User = Depends(organizer_or_admin), db: Session = Depends(get_db)):
    return service.create_venue(db, body, user)


@router.get("/venues", response_model=list[VenueOut], tags=["venues"])  # 2
def list_venues(city: str | None = Query(None, max_length=80), db: Session = Depends(get_db)):
    return service.list_venues(db, city)


# ---------- events ----------

@router.post("/events", response_model=EventOut, status_code=status.HTTP_201_CREATED, tags=["events"])  # 3
def create_event(body: EventIn, user: User = Depends(organizer_or_admin), db: Session = Depends(get_db)):
    return service.create_event(db, body, user)


@router.get("/events", response_model=list[EventOut], tags=["events"])  # 4
def list_events(
    city: str | None = Query(None, max_length=80),
    category: Category | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    q: str | None = Query(None, max_length=100),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    return service.list_events(db, city, category, date_from, date_to, q, limit, offset)


@router.get("/events/{event_id}", response_model=EventOut, tags=["events"])  # 5
def get_event(event_id: int, user: User | None = Depends(get_optional_user), db: Session = Depends(get_db)):
    event = service.get_visible_event(db, event_id, user)
    return service.event_detail(db, event)


@router.patch("/events/{event_id}/status", response_model=EventOut, tags=["events"])  # 6
def change_event_status(
    event_id: int,
    body: EventStatusIn,
    user: User = Depends(organizer_or_admin),
    db: Session = Depends(get_db),
):
    event = service.change_event_status(db, event_id, body.status, user)
    return service.event_detail(db, event)


@router.get("/events/{event_id}/seats", response_model=list[SeatOut], tags=["events"])  # 7
def list_seats(
    event_id: int,
    seat_status: SeatStatus | None = Query(None, alias="status"),
    user: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
):
    event = service.get_visible_event(db, event_id, user)
    return service.list_seats(db, event, seat_status)


# ---------- reservations ----------

@router.post(
    "/reservations", response_model=ReservationOut, status_code=status.HTTP_201_CREATED, tags=["reservations"]
)  # 8
def create_reservation(
    body: ReservationIn,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    user: User = Depends(buyer_only),
    db: Session = Depends(get_db),
):
    code, response = service.run_idempotent(
        db, user.id, idempotency_key, "POST /api/v1/reservations", body.model_dump(mode="json"),
        lambda: service.reserve_seat(db, user, body.seat_id),
    )
    return JSONResponse(status_code=code, content=response)


@router.delete("/reservations/{reservation_id}", response_model=ReservationOut, tags=["reservations"])  # 9
def cancel_reservation(reservation_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return service.cancel_reservation(db, user, reservation_id)


# ---------- orders ----------

@router.post("/orders", response_model=OrderOut, status_code=status.HTTP_201_CREATED, tags=["orders"])  # 10
def create_order(
    body: OrderIn,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    user: User = Depends(buyer_only),
    db: Session = Depends(get_db),
):
    code, response = service.run_idempotent(
        db, user.id, idempotency_key, "POST /api/v1/orders", body.model_dump(mode="json"),
        lambda: service.create_order(db, user, body.reservation_id),
    )
    return JSONResponse(status_code=code, content=response)


@router.get("/orders/me", response_model=list[OrderOut], tags=["orders"])  # 11
def my_orders(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return service.list_my_orders(db, user)


@router.post("/orders/{order_id}/cancel", response_model=OrderOut, tags=["orders"])  # 12
def cancel_order(order_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return service.cancel_order(db, user, order_id)
