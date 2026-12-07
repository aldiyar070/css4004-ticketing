"""HTTP endpoints #13-18 of the tickets module (CONTRACT.md 4.3). Thin layer: validation + roles, logic in service.py."""

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_roles
from app.db.session import get_db
from app.modules.auth.models import User
from app.modules.tickets import service
from app.modules.tickets.schemas import AuditLogOut, NotificationOut, StatsOut, TicketOut, VerifyIn

router = APIRouter(prefix="/api/v1")

organizer_or_admin = require_roles("organizer", "admin")
admin_only = require_roles("admin")


# ---------- tickets ----------

@router.get("/tickets/me", response_model=list[TicketOut], tags=["tickets"])  # 13
def my_tickets(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return service.list_my_tickets(db, user)


@router.get(
    "/tickets/{ticket_id}/download",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
    tags=["tickets"],
)  # 14
def download_ticket(
    ticket_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage=Depends(service.get_storage),
):
    ticket = service.get_own_ticket(db, user, ticket_id)
    pdf = service.download_ticket_pdf(storage, ticket)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="ticket-{ticket.id}.pdf"'},
    )


@router.post("/tickets/verify", response_model=TicketOut, tags=["tickets"])  # 15
def verify_ticket(body: VerifyIn, user: User = Depends(organizer_or_admin), db: Session = Depends(get_db)):
    return service.verify_ticket(db, user, body.code)


# ---------- notifications ----------

@router.get("/notifications/me", response_model=list[NotificationOut], tags=["notifications"])  # 16
def my_notifications(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return service.list_my_notifications(db, user)


@router.patch("/notifications/{notification_id}/read", response_model=NotificationOut, tags=["notifications"])  # 16
def read_notification(notification_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return service.mark_notification_read(db, user, notification_id)


# ---------- admin ----------

@router.get("/admin/stats", response_model=StatsOut, tags=["admin"])  # 17
def admin_stats(
    _: User = Depends(admin_only),
    db: Session = Depends(get_db),
    cache=Depends(service.get_redis),
):
    return service.get_stats(db, cache)


@router.get("/admin/audit-log", response_model=list[AuditLogOut], tags=["admin"])  # 18
def audit_log(
    entity: str | None = Query(None, max_length=40),
    limit: int = Query(50, ge=1, le=100),
    _: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    return service.list_audit_log(db, entity, limit)
