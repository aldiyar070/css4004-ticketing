"""Tickets module tests (owner: Aiday): worker, tickets, verify, notifications, admin stats, audit log.

* PostgreSQL: the real test database (tests/conftest.py), like every other module.
* MinIO: a FAKE in-memory storage (FakeStorage below) is injected into the worker and into the API
  (dependency override of service.get_storage). Reason: CI on GitHub has no MinIO service, and the
  storage is only "put bytes / get bytes"; the real MinIO path is checked by hand on the Docker stack.
* Redis: the REAL Redis (CI has a redis service), but database 15, so tests never touch the cache
  of the running stack (database 0).
* The worker is called directly with process_once() - no sleeping loop in tests (CONTRACT.md 4.4).
"""

import itertools
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest
import redis
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import worker
from app.core.config import settings
from app.main import app
from app.modules.tickets import service
from app.modules.tickets.models import AuditLog, Notification, Ticket
from tests.conftest import TestingSessionLocal, register_and_login

_counter = itertools.count(1)
TEST_REDIS_URL = urlparse(settings.redis_url)._replace(path="/15").geturl()


class FakeStorage:
    """Stands in for MinIO: keeps PDFs in a dict. `broken = True` simulates MinIO being down."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.broken = False

    def put_pdf(self, key: str, data: bytes) -> None:
        self.files[key] = data

    def get_pdf(self, key: str) -> bytes:
        if self.broken:
            raise ConnectionError("MinIO is down")
        return self.files[key]


# ---------- fixtures ----------

@pytest.fixture
def storage():
    return FakeStorage()


@pytest.fixture
def cache():
    r = redis.Redis.from_url(TEST_REDIS_URL, socket_timeout=2)
    r.delete(service.STATS_CACHE_KEY)
    yield r
    r.delete(service.STATS_CACHE_KEY)
    r.close()


@pytest.fixture(autouse=True)
def tickets_deps(client, storage, cache):
    # The `client` fixture clears all overrides when the test ends.
    app.dependency_overrides[service.get_storage] = lambda: storage
    app.dependency_overrides[service.get_redis] = lambda: cache


@pytest.fixture
def org(client):
    return register_and_login(client, "org@test.kz", role="organizer")


@pytest.fixture
def buyer(client):
    return register_and_login(client, "buyer@test.kz")


@pytest.fixture
def other(client):
    return register_and_login(client, "other@test.kz")


# ---------- helpers ----------

def key() -> dict:
    return {"Idempotency-Key": f"tickets-key-{next(_counter)}"}


def create_event(client, org) -> int:
    """Published event with 18 seats, 10 days from now (so refunds are still allowed)."""
    n = next(_counter)
    r = client.post("/api/v1/venues", headers=org, json={"name": f"Hall {n}", "city": "Almaty", "address": f"St {n}"})
    assert r.status_code == 201, r.text
    r = client.post("/api/v1/events", headers=org, json={
        "venue_id": r.json()["id"], "title": f"Concert {n}", "category": "concert",
        "starts_at": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(),
        "sections": [{"name": "VIP", "rows": 2, "seats_per_row": 3, "price_kzt": 5000},
                     {"name": "A", "rows": 3, "seats_per_row": 4, "price_kzt": 2000}],
    })
    assert r.status_code == 201, r.text
    event_id = r.json()["id"]
    r = client.patch(f"/api/v1/events/{event_id}/status", headers=org, json={"status": "published"})
    assert r.status_code == 200, r.text
    return event_id


def seat_ids(client, event_id: int) -> list[int]:
    return [s["id"] for s in client.get(f"/api/v1/events/{event_id}/seats").json()]


def reserve(client, user, seat_id: int) -> dict:
    r = client.post("/api/v1/reservations", headers={**user, **key()}, json={"seat_id": seat_id})
    assert r.status_code == 201, r.text
    return r.json()


def buy(client, user, seat_id: int) -> dict:
    """Reserve + pay through the orders API (Zhalaladin's endpoints), returns the order."""
    reservation = reserve(client, user, seat_id)
    r = client.post("/api/v1/orders", headers={**user, **key()}, json={"reservation_id": reservation["id"]})
    assert r.status_code == 201, r.text
    return r.json()


def issued_ticket(client, db, storage, org, user) -> dict:
    """Buys one seat, runs the worker once, returns the ticket as the owner sees it."""
    event_id = create_event(client, org)
    buy(client, user, seat_ids(client, event_id)[0])
    worker.process_once(db, storage)
    tickets = client.get("/api/v1/tickets/me", headers=user).json()
    assert len(tickets) == 1, tickets
    return tickets[0]


def verify(client, user, code: str):
    return client.post("/api/v1/tickets/verify", headers=user, json={"code": code})


# ---------- unit tests (pure logic) ----------

def test_ticket_pdf_generation_returns_pdf_bytes():
    pdf = worker.generate_ticket_pdf(str(uuid.uuid4()), order_id=1, seat_id=2, amount_kzt=5000)
    assert isinstance(pdf, bytes)
    assert pdf.startswith(b"%PDF")
    assert len(pdf) > 1000  # contains the QR image, not an empty page


def test_verify_status_rules():
    assert service.verify_error("valid", "paid") is None
    assert service.verify_error("used", "paid")[0] == 409
    assert service.verify_error("void", "refunded")[0] == 400
    # Order refunded but the worker has not voided the ticket yet (<= 2 s window): still rejected.
    assert service.verify_error("valid", "refunded")[0] == 400
    assert service.verify_error("used", "refunded")[0] == 409


# ---------- worker ----------

def test_worker_issues_ticket_notification_and_audit(client, db, storage, org, buyer):
    event_id = create_event(client, org)
    order = buy(client, buyer, seat_ids(client, event_id)[0])

    # Eventual consistency: right after payment there is no ticket yet.
    assert client.get("/api/v1/tickets/me", headers=buyer).json() == []

    assert worker.process_once(db, storage) == (1, 0)
    assert worker.process_once(db, storage) == (0, 0)  # nothing left: never a second ticket

    tickets = client.get("/api/v1/tickets/me", headers=buyer).json()
    assert len(tickets) == 1
    assert tickets[0]["order_id"] == order["id"]
    assert tickets[0]["status"] == "valid"
    assert list(storage.files) == [f"tickets/{order['id']}.pdf"]

    notifications = client.get("/api/v1/notifications/me", headers=buyer).json()
    assert [n["type"] for n in notifications] == ["ticket_issued"]
    audit = db.scalars(select(AuditLog)).all()
    assert [(a.action, a.actor_id, a.entity_id) for a in audit] == [("ticket.issued", None, tickets[0]["id"])]


def test_two_workers_in_parallel_issue_each_ticket_exactly_once(client, db, storage, org, buyer):
    """Two worker replicas at the same time (FOR UPDATE SKIP LOCKED + UNIQUE order_id)."""
    event_id = create_event(client, org)
    for seat_id in seat_ids(client, event_id)[:12]:
        buy(client, buyer, seat_id)

    def one_pass(_):
        session = TestingSessionLocal()
        try:
            return worker.process_once(session, storage)[0]
        except IntegrityError:
            # UNIQUE(order_id) stopped a duplicate ticket; the real worker logs it and retries next loop.
            return 0
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(one_pass, range(2)))
    while worker.process_once(db, storage)[0]:  # finish whatever is left (batch size is 10)
        pass

    assert db.scalar(select(func.count()).select_from(Ticket)) == 12
    assert db.scalar(select(func.count(func.distinct(Ticket.order_id)))) == 12
    assert db.scalar(select(func.count()).select_from(Notification)) == 12
    assert len(storage.files) == 12


# ---------- #13 my tickets ----------

def test_my_tickets_shows_only_own_tickets(client, db, storage, org, buyer, other):
    event_id = create_event(client, org)
    seats = seat_ids(client, event_id)
    mine = buy(client, buyer, seats[0])
    theirs = buy(client, other, seats[1])
    worker.process_once(db, storage)

    assert [t["order_id"] for t in client.get("/api/v1/tickets/me", headers=buyer).json()] == [mine["id"]]
    assert [t["order_id"] for t in client.get("/api/v1/tickets/me", headers=other).json()] == [theirs["id"]]
    assert client.get("/api/v1/tickets/me").status_code == 401


# ---------- #14 download ----------

def test_download_pdf_only_for_owner(client, db, storage, org, buyer, other):
    ticket = issued_ticket(client, db, storage, org, buyer)
    url = f"/api/v1/tickets/{ticket['id']}/download"

    r = client.get(url, headers=buyer)
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF")
    assert r.content == storage.files[f"tickets/{ticket['order_id']}.pdf"]

    assert client.get(url, headers=other).status_code == 403  # someone else's ticket
    assert client.get("/api/v1/tickets/999999/download", headers=buyer).status_code == 404
    assert client.get(url).status_code == 401


def test_download_when_storage_is_down_returns_503(client, db, storage, org, buyer):
    ticket = issued_ticket(client, db, storage, org, buyer)
    storage.broken = True
    r = client.get(f"/api/v1/tickets/{ticket['id']}/download", headers=buyer)
    assert r.status_code == 503, r.text


# ---------- #15 verify ----------

def test_verify_roles_and_validation(client, db, storage, org, buyer):
    ticket = issued_ticket(client, db, storage, org, buyer)
    assert verify(client, buyer, ticket["code"]).status_code == 403  # buyers cannot check tickets
    assert client.post("/api/v1/tickets/verify", json={"code": ticket["code"]}).status_code == 401
    assert verify(client, org, "").status_code == 422
    assert verify(client, org, "x" * 37).status_code == 422


def test_verify_200_then_409_and_audit(client, db, storage, org, buyer, admin_headers):
    ticket = issued_ticket(client, db, storage, org, buyer)

    r = verify(client, org, ticket["code"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "used"
    assert r.json()["used_at"] is not None

    assert verify(client, org, ticket["code"]).status_code == 409  # second scan at the door
    assert verify(client, admin_headers, ticket["code"]).status_code == 409
    assert verify(client, org, str(uuid.uuid4())).status_code == 404

    assert client.get("/api/v1/tickets/me", headers=buyer).json()[0]["status"] == "used"
    used = db.scalars(select(AuditLog).where(AuditLog.action == "ticket.used")).all()
    assert len(used) == 1
    assert used[0].actor_id is not None and used[0].entity_id == ticket["id"]


def test_parallel_verify_of_one_code_exactly_one_200(client, db, storage, org, buyer):
    """20 scanners read the same QR code at the same moment -> exactly one is let in."""
    ticket = issued_ticket(client, db, storage, org, buyer)

    def scan(_):
        return verify(client, org, ticket["code"]).status_code

    with ThreadPoolExecutor(max_workers=20) as pool:
        codes = list(pool.map(scan, range(20)))

    assert codes.count(200) == 1, codes
    assert codes.count(409) == 19, codes
    assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "ticket.used")) == 1


def test_refunded_order_ticket_is_void(client, db, storage, org, buyer):
    ticket = issued_ticket(client, db, storage, org, buyer)
    r = client.post(f"/api/v1/orders/{ticket['order_id']}/cancel", headers=buyer)
    assert r.status_code == 200, r.text

    # The worker has not run yet, but the order is refunded -> rejected anyway.
    assert verify(client, org, ticket["code"]).status_code == 400

    assert worker.process_once(db, storage) == (0, 1)
    assert client.get("/api/v1/tickets/me", headers=buyer).json()[0]["status"] == "void"
    assert verify(client, org, ticket["code"]).status_code == 400
    assert worker.process_once(db, storage) == (0, 0)  # voided only once
    types = [n["type"] for n in client.get("/api/v1/notifications/me", headers=buyer).json()]
    assert types == ["order_refunded", "ticket_issued"]  # newest first


# ---------- #16 notifications ----------

def test_notifications_mark_read_only_own(client, db, storage, org, buyer, other):
    issued_ticket(client, db, storage, org, buyer)
    notification = client.get("/api/v1/notifications/me", headers=buyer).json()[0]
    assert notification["is_read"] is False

    url = f"/api/v1/notifications/{notification['id']}/read"
    assert client.patch(url, headers=other).status_code == 403
    r = client.patch(url, headers=buyer)
    assert r.status_code == 200 and r.json()["is_read"] is True
    assert client.patch(url, headers=buyer).status_code == 200  # marking twice is fine
    assert client.get("/api/v1/notifications/me", headers=buyer).json()[0]["is_read"] is True

    assert client.get("/api/v1/notifications/me", headers=other).json() == []
    assert client.patch("/api/v1/notifications/999999/read", headers=buyer).status_code == 404
    assert client.get("/api/v1/notifications/me").status_code == 401


# ---------- #17 admin stats ----------

def test_admin_stats_cache_miss_hit_and_staleness(client, db, cache, org, buyer, admin_headers):
    event_id = create_event(client, org)
    seats = seat_ids(client, event_id)
    order = buy(client, buyer, seats[0])
    reserve(client, buyer, seats[1])

    first = client.get("/api/v1/admin/stats", headers=admin_headers)
    assert first.status_code == 200, first.text
    assert first.json()["cached"] is False  # miss: computed from PostgreSQL
    row = next(e for e in first.json()["events"] if e["event_id"] == event_id)
    assert (row["seats_total"], row["seats_sold"], row["seats_reserved"]) == (18, 1, 1)
    assert row["revenue_kzt"] == order["amount_kzt"]
    assert 0 < cache.ttl(service.STATS_CACHE_KEY) <= 30

    second = client.get("/api/v1/admin/stats", headers=admin_headers).json()
    assert second["cached"] is True  # hit: served from Redis
    assert second["events"] == first.json()["events"]
    assert second["generated_at"] == first.json()["generated_at"]

    # A new sale inside the 30 s window is NOT visible yet: that is the accepted staleness (EL).
    buy(client, buyer, seats[2])
    stale = client.get("/api/v1/admin/stats", headers=admin_headers).json()
    assert stale["cached"] is True
    assert next(e for e in stale["events"] if e["event_id"] == event_id)["seats_sold"] == 1

    cache.delete(service.STATS_CACHE_KEY)  # same as the 30 s TTL running out
    fresh = client.get("/api/v1/admin/stats", headers=admin_headers).json()
    assert fresh["cached"] is False
    assert next(e for e in fresh["events"] if e["event_id"] == event_id)["seats_sold"] == 2


def test_admin_stats_still_work_when_redis_is_down(client, admin_headers):
    dead = redis.Redis(host="127.0.0.1", port=1, socket_timeout=0.2, socket_connect_timeout=0.2)
    app.dependency_overrides[service.get_redis] = lambda: dead
    r = client.get("/api/v1/admin/stats", headers=admin_headers)
    assert r.status_code == 200, r.text
    assert r.json()["cached"] is False


def test_admin_endpoints_need_admin_role(client, buyer, org):
    for url in ("/api/v1/admin/stats", "/api/v1/admin/audit-log"):
        assert client.get(url, headers=buyer).status_code == 403
        assert client.get(url, headers=org).status_code == 403
        assert client.get(url).status_code == 401


# ---------- #18 audit log ----------

def test_audit_log_filter_and_limit(client, db, storage, org, buyer, admin_headers):
    event_id = create_event(client, org)
    seats = seat_ids(client, event_id)
    buy(client, buyer, seats[0])
    buy(client, buyer, seats[1])
    worker.process_once(db, storage)
    code = client.get("/api/v1/tickets/me", headers=buyer).json()[0]["code"]
    assert verify(client, org, code).status_code == 200

    rows = client.get("/api/v1/admin/audit-log?entity=ticket", headers=admin_headers).json()
    assert [r["action"] for r in rows] == ["ticket.used", "ticket.issued", "ticket.issued"]  # newest first
    assert rows[0]["actor_id"] is not None and rows[1]["actor_id"] is None

    assert client.get("/api/v1/admin/audit-log?entity=order", headers=admin_headers).json() == []
    assert len(client.get("/api/v1/admin/audit-log?limit=1", headers=admin_headers).json()) == 1
    assert client.get("/api/v1/admin/audit-log?limit=0", headers=admin_headers).status_code == 422
    assert client.get("/api/v1/admin/audit-log?limit=101", headers=admin_headers).status_code == 422
