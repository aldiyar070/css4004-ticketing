"""Background worker (owner: Aiday): issues tickets for paid orders, voids tickets of refunded orders.

Run as:  python -m app.worker      (docker compose service `worker`, 2 replicas)

Design (CONTRACT.md 4.2):
* The worker only READS the orders table (it never changes Zhalaladin's data).
* `FOR UPDATE OF orders SKIP LOCKED`: two worker replicas never take the same order. A row that
  another worker has locked is skipped instead of waited for.
* UNIQUE tickets.order_id: even if something still goes wrong (crash, retry), the database
  refuses a second ticket for the same order.
* Lock order: the worker locks only orders (or tickets) rows. It never locks `users` rows, so it
  cannot recreate the users-row deadlock described in docs/lld-orders.md.
* If MinIO or the database is down, the error is logged and the next loop tries again.
"""

import io
import logging
import os
import time
import uuid

import qrcode
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from sqlalchemy import select
from sqlalchemy.orm import Session

# The worker runs as a separate process, so it must import ALL models itself.
# Without this SQLAlchemy does not know the `users` table (audit_log.actor_id points to it).
import app.db.models  # noqa: F401
from app.modules.orders.models import Order
from app.modules.tickets.models import AuditLog, Notification, Ticket

log = logging.getLogger("worker")

BUCKET = "tickets"
BATCH_SIZE = 10
LOOP_SECONDS = 2


# ---------- storage (MinIO) ----------

class MinioStorage:
    """Thin wrapper so tests can pass a fake storage instead of the real MinIO."""

    def __init__(self) -> None:
        from minio import Minio

        self.client = Minio(
            os.getenv("MINIO_ENDPOINT", "minio:9000"),
            access_key=os.getenv("MINIO_ACCESS_KEY", "minioadmin"),
            secret_key=os.getenv("MINIO_SECRET_KEY", "minioadmin123"),
            secure=False,
        )

    def ensure_bucket(self) -> None:
        from minio.error import S3Error

        try:
            if not self.client.bucket_exists(BUCKET):
                self.client.make_bucket(BUCKET)
        except S3Error as exc:
            # Two worker replicas may create the bucket at the same moment: that is fine.
            if exc.code not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                raise

    def put_pdf(self, key: str, data: bytes) -> None:
        self.client.put_object(BUCKET, key, io.BytesIO(data), len(data), content_type="application/pdf")

    def get_pdf(self, key: str) -> bytes:
        """Used by GET /api/v1/tickets/{id}/download. A ticket PDF is ~10 KB, so it is read whole."""
        response = self.client.get_object(BUCKET, key)
        try:
            return response.read()
        finally:
            response.close()
            response.release_conn()  # give the HTTP connection back to the pool


# ---------- pure logic ----------

def generate_ticket_pdf(code: str, order_id: int, seat_id: int, amount_kzt: int) -> bytes:
    """One-page PDF with the ticket data and a QR code that contains `code`."""
    qr_png = io.BytesIO()
    qrcode.make(code).save(qr_png, format="PNG")
    qr_png.seek(0)

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=A4)
    _, height = A4
    pdf.setFont("Helvetica-Bold", 26)
    pdf.drawString(50, height - 80, "Event Ticket")
    pdf.setFont("Helvetica", 14)
    pdf.drawString(50, height - 130, f"Order: #{order_id}")
    pdf.drawString(50, height - 155, f"Seat id: {seat_id}")
    pdf.drawString(50, height - 180, f"Price: {amount_kzt} KZT")
    pdf.drawImage(ImageReader(qr_png), 50, height - 450, width=240, height=240)
    pdf.setFont("Helvetica", 9)
    pdf.drawString(50, height - 465, code)
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


# ---------- the two jobs ----------

def issue_tickets(db: Session, storage) -> int:
    """Paid orders without a ticket -> ticket + PDF in MinIO + notification + audit row."""
    stmt = (
        select(Order)
        .outerjoin(Ticket, Ticket.order_id == Order.id)
        .where(Order.status == "paid", Ticket.id.is_(None))
        .order_by(Order.id)
        .limit(BATCH_SIZE)
        .with_for_update(of=Order, skip_locked=True)
    )
    orders = list(db.scalars(stmt))
    for order in orders:
        code = str(uuid.uuid4())
        key = f"tickets/{order.id}.pdf"
        ticket = Ticket(order_id=order.id, code=code, object_key=key)
        db.add(ticket)
        # flush first: UNIQUE(order_id) is checked here, BEFORE anything is uploaded,
        # so a second worker can never overwrite the PDF with a different QR code.
        db.flush()
        storage.put_pdf(key, generate_ticket_pdf(code, order.id, order.seat_id, order.amount_kzt))
        db.add(Notification(user_id=order.user_id, type="ticket_issued",
                            message=f"Your ticket for order #{order.id} is ready."))
        db.add(AuditLog(actor_id=None, action="ticket.issued", entity="ticket", entity_id=ticket.id,
                        details={"order_id": order.id}))
    return len(orders)


def void_refunded_tickets(db: Session) -> int:
    """Valid tickets whose order was refunded -> void + notification + audit row."""
    stmt = (
        select(Ticket, Order.user_id)
        .join(Order, Order.id == Ticket.order_id)
        .where(Order.status == "refunded", Ticket.status == "valid")
        .order_by(Ticket.id)
        .limit(BATCH_SIZE)
        .with_for_update(of=Ticket, skip_locked=True)
    )
    rows = db.execute(stmt).all()
    for ticket, user_id in rows:
        ticket.status = "void"
        db.add(Notification(user_id=user_id, type="order_refunded",
                            message=f"Order #{ticket.order_id} was refunded, its ticket is no longer valid."))
        db.add(AuditLog(actor_id=None, action="ticket.voided", entity="ticket", entity_id=ticket.id,
                        details={"order_id": ticket.order_id}))
    return len(rows)


def process_once(db: Session, storage=None) -> tuple[int, int]:
    """One pass of the worker. Returns (tickets issued, tickets voided).

    Tests call this directly (no sleeping loop). `storage` can be a fake object with put_pdf().
    """
    storage = storage or MinioStorage()
    try:
        issued = issue_tickets(db, storage)
        db.commit()  # ticket rows + notifications + audit rows are saved together
        voided = void_refunded_tickets(db)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return issued, voided


# ---------- main loop ----------

def main() -> None:
    from app.db.session import SessionLocal

    logging.basicConfig(level=logging.INFO, format="%(asctime)s worker %(levelname)s %(message)s")
    storage = MinioStorage()
    while True:  # MinIO may still be starting: keep trying instead of crashing
        try:
            storage.ensure_bucket()
            break
        except Exception:
            log.exception("MinIO is not ready, retrying")
            time.sleep(LOOP_SECONDS)

    log.info("worker started")
    while True:
        try:
            with SessionLocal() as db:
                issued, voided = process_once(db, storage)
            if issued or voided:
                log.info("issued=%s voided=%s", issued, voided)
        except Exception:
            log.exception("worker pass failed, will retry")
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    main()