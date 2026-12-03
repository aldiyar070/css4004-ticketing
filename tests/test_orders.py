"""Orders module tests (owner: Zhalaladin): venues, events, seats, reservations, orders, idempotency.

All integration tests use the real PostgreSQL test database (see tests/conftest.py).
"""

import itertools
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update

from app.core.security import create_access_token, hash_password
from app.modules.auth.models import User
from app.modules.orders import service
from app.modules.orders.models import Order, Reservation, Seat
from app.modules.orders.schemas import EventIn, SectionIn
from tests.conftest import register_and_login

_counter = itertools.count(1)


# ---------- helpers ----------

def future(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def key() -> dict:
    """A fresh Idempotency-Key header."""
    return {"Idempotency-Key": f"test-key-{next(_counter)}"}


def make_buyers(db, n: int) -> list[dict]:
    """Inserts n buyers directly (bcrypt once, not n times) and returns their Authorization headers."""
    pw = hash_password("Passw0rd123")
    users = [User(email=f"bulk{next(_counter)}@test.kz", password_hash=pw, full_name="Bulk Buyer", role_id=1)
             for _ in range(n)]
    db.add_all(users)
    db.commit()
    return [{"Authorization": f"Bearer {create_access_token(u.id, 'buyer')}"} for u in users]


SECTIONS = [
    {"name": "VIP", "rows": 2, "seats_per_row": 3, "price_kzt": 5000},
    {"name": "A", "rows": 3, "seats_per_row": 4, "price_kzt": 2000},
]  # 6 + 12 = 18 seats


def create_event(client, org, *, publish=True, starts_in=timedelta(days=10), city="Almaty",
                 category="concert", title="Test Concert", sections=SECTIONS) -> dict:
    n = next(_counter)
    r = client.post("/api/v1/venues", headers=org,
                    json={"name": f"Hall {n}", "city": city, "address": f"Street {n}"})
    assert r.status_code == 201, r.text
    r = client.post("/api/v1/events", headers=org, json={
        "venue_id": r.json()["id"], "title": title, "category": category,
        "starts_at": (datetime.now(timezone.utc) + starts_in).isoformat(), "sections": sections,
    })
    assert r.status_code == 201, r.text
    event = r.json()
    if publish:
        r = client.patch(f"/api/v1/events/{event['id']}/status", headers=org, json={"status": "published"})
        assert r.status_code == 200, r.text
        event = r.json()
    return event


def seat_ids(client, event_id: int, headers=None) -> list[int]:
    r = client.get(f"/api/v1/events/{event_id}/seats", headers=headers or {})
    assert r.status_code == 200, r.text
    return [s["id"] for s in r.json()]


def reserve(client, buyer, seat_id, headers_key=None):
    return client.post("/api/v1/reservations", headers={**buyer, **(headers_key or key())}, json={"seat_id": seat_id})


def buy(client, buyer, seat_id) -> dict:
    r = reserve(client, buyer, seat_id)
    assert r.status_code == 201, r.text
    r = client.post("/api/v1/orders", headers={**buyer, **key()}, json={"reservation_id": r.json()["id"]})
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture
def org(client):
    return register_and_login(client, "org@test.kz", role="organizer")


@pytest.fixture
def buyer(client):
    return register_and_login(client, "buyer@test.kz")


# ---------- unit tests (pure logic, no HTTP) ----------

def test_status_transitions():
    assert service.can_transition("draft", "published")
    assert service.can_transition("draft", "cancelled")
    assert service.can_transition("published", "cancelled")
    assert not service.can_transition("published", "draft")
    assert not service.can_transition("cancelled", "published")
    assert not service.can_transition("draft", "draft")


def test_refund_deadline_rule():
    starts = datetime(2030, 1, 10, 20, 0, tzinfo=timezone.utc)
    assert service.refund_allowed(starts, starts - timedelta(days=2))
    assert service.refund_allowed(starts, starts - timedelta(hours=24))  # exactly 24 h before: still allowed
    assert not service.refund_allowed(starts, starts - timedelta(hours=23, minutes=59))
    assert not service.refund_allowed(starts, starts + timedelta(hours=1))


def test_generate_seats_from_sections():
    seats = service.generate_seats([SectionIn(name="VIP", rows=2, seats_per_row=3, price_kzt=5000),
                                    SectionIn(name="A", rows=1, seats_per_row=2, price_kzt=1000)])
    assert len(seats) == 8
    assert seats[0] == {"section": "VIP", "row_label": "A", "seat_number": 1, "price_kzt": 5000}
    assert seats[5] == {"section": "VIP", "row_label": "B", "seat_number": 3, "price_kzt": 5000}
    assert {s["row_label"] for s in seats if s["section"] == "A"} == {"A"}


def test_request_hash_is_canonical():
    assert service.request_hash({"a": 1, "b": 2}) == service.request_hash({"b": 2, "a": 1})
    assert service.request_hash({"seat_id": 1}) != service.request_hash({"seat_id": 2})
    assert len(service.request_hash({})) == 64


def test_event_schema_validation():
    base = {"venue_id": 1, "title": "T", "category": "concert", "starts_at": future(days=1),
            "sections": [{"name": "A", "rows": 1, "seats_per_row": 1, "price_kzt": 100}]}
    EventIn(**base)  # valid
    bad = [
        {"starts_at": future(days=-1)},  # in the past
        {"category": "party"},  # not in the list
        {"sections": []},  # at least one section
        {"sections": [{"name": "A", "rows": 27, "seats_per_row": 1, "price_kzt": 100}]},  # max 26 rows
        {"sections": [{"name": "A", "rows": 1, "seats_per_row": 51, "price_kzt": 100}]},  # max 50 seats
        {"sections": [{"name": "A", "rows": 1, "seats_per_row": 1, "price_kzt": 0}]},  # price > 0
        {"sections": [{"name": "A", "rows": 1, "seats_per_row": 1, "price_kzt": 100}] * 2},  # duplicate names
        {"title": "   "},
    ]
    for change in bad:
        with pytest.raises(ValidationError):
            EventIn(**{**base, **change})


# ---------- venues (#1, #2) ----------

def test_create_and_list_venues(client, org, buyer):
    body = {"name": "Arena", "city": "Almaty", "address": "Abay 1"}
    r = client.post("/api/v1/venues", headers=org, json=body)
    assert r.status_code == 201 and r.json()["name"] == "Arena"
    client.post("/api/v1/venues", headers=org, json={"name": "Hall", "city": "Astana", "address": "X 2"})

    assert client.post("/api/v1/venues", headers=org, json=body).status_code == 409  # same name + city
    assert client.post("/api/v1/venues", headers=buyer, json={**body, "name": "B"}).status_code == 403
    assert client.post("/api/v1/venues", json={**body, "name": "C"}).status_code == 401
    assert client.post("/api/v1/venues", headers=org, json={**body, "name": " "}).status_code == 422

    assert len(client.get("/api/v1/venues").json()) == 2
    almaty = client.get("/api/v1/venues", params={"city": "almaty"}).json()
    assert [v["name"] for v in almaty] == ["Arena"]


# ---------- events (#3 - #7) ----------

def test_create_event_generates_seats(client, org):
    event = create_event(client, org, publish=False)
    assert event["status"] == "draft"
    assert event["total_seats"] == 18 and event["available_seats"] == 18
    assert event["min_price_kzt"] == 2000

    seats = client.get(f"/api/v1/events/{event['id']}/seats", headers=org).json()
    assert len(seats) == 18
    vip = [s for s in seats if s["section"] == "VIP"]
    assert {s["row_label"] for s in vip} == {"A", "B"} and all(s["price_kzt"] == 5000 for s in vip)


def test_create_event_errors(client, org, buyer):
    body = {"venue_id": 9999, "title": "X", "category": "sport", "starts_at": future(days=3), "sections": SECTIONS}
    assert client.post("/api/v1/events", headers=org, json=body).status_code == 404  # venue not found
    assert client.post("/api/v1/events", headers=buyer, json=body).status_code == 403
    assert client.post("/api/v1/events", headers=org, json={**body, "starts_at": future(days=-1)}).status_code == 422


def test_draft_event_visible_only_to_owner_and_admin(client, org, admin_headers):
    event = create_event(client, org, publish=False)
    other_org = register_and_login(client, "org2@test.kz", role="organizer")
    url = f"/api/v1/events/{event['id']}"
    assert client.get(url).status_code == 404
    assert client.get(url, headers=other_org).status_code == 404
    assert client.get(f"{url}/seats").status_code == 404
    assert client.get(url, headers=org).status_code == 200
    assert client.get(url, headers=admin_headers).status_code == 200
    assert client.get("/api/v1/events").json() == []  # drafts are never listed
    assert client.get("/api/v1/events/9999").status_code == 404


def test_event_status_transitions(client, org, admin_headers):
    event = create_event(client, org, publish=False)
    other_org = register_and_login(client, "org2@test.kz", role="organizer")
    url = f"/api/v1/events/{event['id']}/status"

    assert client.patch(url, headers=other_org, json={"status": "published"}).status_code == 403
    assert client.patch(url, headers=org, json={"status": "sold_out"}).status_code == 422
    assert client.patch(url, headers=org, json={"status": "published"}).status_code == 200
    assert client.patch(url, headers=org, json={"status": "draft"}).status_code == 400  # published -> draft
    assert client.patch(url, headers=admin_headers, json={"status": "cancelled"}).status_code == 200
    assert client.patch(url, headers=org, json={"status": "published"}).status_code == 400  # cancelled is final
    assert client.patch("/api/v1/events/9999/status", headers=org, json={"status": "published"}).status_code == 404


def test_list_events_filters_and_counts(client, org, buyer):
    concert = create_event(client, org, title="Jazz Night", city="Almaty", starts_in=timedelta(days=5))
    create_event(client, org, title="Football Final", category="sport", city="Astana", starts_in=timedelta(days=20))
    buy(client, buyer, seat_ids(client, concert["id"])[0])  # one seat sold

    events = client.get("/api/v1/events").json()
    assert [e["title"] for e in events] == ["Jazz Night", "Football Final"]  # ordered by date
    assert events[0]["available_seats"] == 17 and events[0]["min_price_kzt"] == 2000

    def titles(**params):
        return [e["title"] for e in client.get("/api/v1/events", params=params).json()]

    assert titles(city="astana") == ["Football Final"]
    assert titles(category="concert") == ["Jazz Night"]
    assert titles(q="jazz") == ["Jazz Night"]
    assert titles(q="%") == []  # '%' is searched literally, not as a wildcard
    assert titles(date_from=future(days=10)) == ["Football Final"]
    assert titles(date_to=future(days=10)) == ["Jazz Night"]
    assert titles(limit=1, offset=1) == ["Football Final"]
    assert client.get("/api/v1/events", params={"limit": 101}).status_code == 422


def test_seat_map_status_filter(client, org, buyer):
    event = create_event(client, org)
    ids = seat_ids(client, event["id"])
    assert reserve(client, buyer, ids[0]).status_code == 201
    url = f"/api/v1/events/{event['id']}/seats"
    assert [s["id"] for s in client.get(url, params={"status": "reserved"}).json()] == [ids[0]]
    assert len(client.get(url, params={"status": "available"}).json()) == 17


# ---------- reservations (#8, #9) ----------

def test_reserve_seat_and_conflict(client, org, buyer):
    event = create_event(client, org)
    seat = seat_ids(client, event["id"])[0]
    other = register_and_login(client, "other@test.kz")

    r = reserve(client, buyer, seat)
    assert r.status_code == 201
    body = r.json()
    assert body["seat_id"] == seat and body["status"] == "active"
    expires = datetime.fromisoformat(body["expires_at"])
    assert timedelta(minutes=9) < expires - datetime.now(timezone.utc) <= timedelta(minutes=10)

    assert reserve(client, other, seat).status_code == 409  # seat taken
    assert reserve(client, buyer, 999999).status_code == 404
    assert reserve(client, org, seat).status_code == 403  # only buyers reserve
    r = client.post("/api/v1/reservations", headers=buyer, json={"seat_id": seat})
    assert r.status_code == 400  # Idempotency-Key missing
    r = client.post("/api/v1/reservations", headers={**buyer, "Idempotency-Key": "k" * 65}, json={"seat_id": seat})
    assert r.status_code == 400  # key too long


def test_cannot_reserve_draft_or_past_event(client, org, buyer, db):
    draft = create_event(client, org, publish=False)
    assert reserve(client, buyer, seat_ids(client, draft["id"], org)[0]).status_code == 400

    event = create_event(client, org)
    seat = seat_ids(client, event["id"])[0]
    db.execute(update(service.Event).where(service.Event.id == event["id"])
               .values(starts_at=datetime.now(timezone.utc) - timedelta(hours=1)))
    db.commit()
    assert reserve(client, buyer, seat).status_code == 400


def test_max_four_active_reservations(client, org, buyer):
    event = create_event(client, org)
    ids = seat_ids(client, event["id"])
    for seat in ids[:4]:
        assert reserve(client, buyer, seat).status_code == 201
    r = reserve(client, buyer, ids[4])
    assert r.status_code == 400 and "4" in r.json()["detail"]


def test_cancel_reservation(client, org, buyer, db):
    event = create_event(client, org)
    seat = seat_ids(client, event["id"])[0]
    res_id = reserve(client, buyer, seat).json()["id"]
    other = register_and_login(client, "other@test.kz")

    assert client.delete(f"/api/v1/reservations/{res_id}", headers=other).status_code == 403
    assert client.delete("/api/v1/reservations/999999", headers=buyer).status_code == 404
    r = client.delete(f"/api/v1/reservations/{res_id}", headers=buyer)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert db.get(Seat, seat).status == "available"
    assert client.delete(f"/api/v1/reservations/{res_id}", headers=buyer).status_code == 400  # already cancelled
    assert reserve(client, other, seat).status_code == 201  # seat can be held again


def test_expired_reservation_is_released_lazily(client, org, buyer, db):
    event = create_event(client, org)
    seat = seat_ids(client, event["id"])[0]
    old_id = reserve(client, buyer, seat).json()["id"]
    db.execute(update(Reservation).where(Reservation.id == old_id)
               .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
    db.commit()

    other = register_and_login(client, "other@test.kz")
    assert reserve(client, other, seat).status_code == 201
    db.expire_all()
    assert db.get(Reservation, old_id).status == "expired"


# ---------- orders (#10 - #12) ----------

def test_full_purchase_flow(client, org, buyer, db):
    event = create_event(client, org)
    seats = client.get(f"/api/v1/events/{event['id']}/seats").json()
    seat = next(s["id"] for s in seats if s["section"] == "VIP")  # 5000 KZT
    order = buy(client, buyer, seat)
    assert order["status"] == "paid" and order["amount_kzt"] == 5000 and order["seat_id"] == seat
    assert db.get(Seat, seat).status == "sold"
    assert db.get(Reservation, order["reservation_id"]).status == "converted"

    mine = client.get("/api/v1/orders/me", headers=buyer).json()
    assert [o["id"] for o in mine] == [order["id"]]
    assert client.get("/api/v1/orders/me").status_code == 401


def test_order_errors(client, org, buyer, db):
    event = create_event(client, org)
    ids = seat_ids(client, event["id"])
    other = register_and_login(client, "other@test.kz")
    res_id = reserve(client, buyer, ids[0]).json()["id"]

    def order(headers, rid, k=None):
        return client.post("/api/v1/orders", headers={**headers, **(k or key())}, json={"reservation_id": rid})

    assert order(other, res_id).status_code == 403  # not your reservation
    assert order(buyer, 999999).status_code == 404
    assert client.post("/api/v1/orders", headers=buyer, json={"reservation_id": res_id}).status_code == 400  # no key
    assert order(buyer, res_id).status_code == 201
    assert order(buyer, res_id).status_code == 409  # already converted (new key -> new attempt)

    expired_id = reserve(client, buyer, ids[1]).json()["id"]
    db.execute(update(Reservation).where(Reservation.id == expired_id)
               .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    db.commit()
    r = order(buyer, expired_id)
    assert r.status_code == 409 and r.json()["detail"] == "Reservation expired"


def test_refund_and_resell(client, org, buyer, db):
    event = create_event(client, org)
    seat = seat_ids(client, event["id"])[0]
    order = buy(client, buyer, seat)
    other = register_and_login(client, "other@test.kz")

    assert client.post(f"/api/v1/orders/{order['id']}/cancel", headers=other).status_code == 403
    assert client.post("/api/v1/orders/999999/cancel", headers=buyer).status_code == 404
    r = client.post(f"/api/v1/orders/{order['id']}/cancel", headers=buyer)
    assert r.status_code == 200 and r.json()["status"] == "refunded" and r.json()["refunded_at"]
    assert client.post(f"/api/v1/orders/{order['id']}/cancel", headers=buyer).status_code == 400  # twice
    db.expire_all()
    assert db.get(Seat, seat).status == "available"

    # The partial UNIQUE index only counts 'paid' orders, so the refunded seat can be sold again.
    second = buy(client, other, seat)
    assert second["status"] == "paid"
    assert db.scalar(select(func.count()).select_from(Order).where(Order.seat_id == seat)) == 2


def test_refund_closed_24h_before_event(client, org, buyer):
    event = create_event(client, org, starts_in=timedelta(hours=23))
    order = buy(client, buyer, seat_ids(client, event["id"])[0])
    r = client.post(f"/api/v1/orders/{order['id']}/cancel", headers=buyer)
    assert r.status_code == 400 and "24 hours" in r.json()["detail"]


# ---------- concurrency (CONTRACT.md 3.4) ----------

def test_50_buyers_same_seat_exactly_one_wins(client, org, db):
    """50 buyers press "reserve" on the same seat at the same moment -> exactly 1 x 201 and 49 x 409."""
    event = create_event(client, org)
    seat = seat_ids(client, event["id"])[0]
    buyers = make_buyers(db, 50)

    def attempt(headers):
        return reserve(client, headers, seat).status_code

    with ThreadPoolExecutor(max_workers=50) as pool:
        codes = list(pool.map(attempt, buyers))

    assert codes.count(201) == 1, codes
    assert codes.count(409) == 49, codes
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(Reservation).where(Reservation.seat_id == seat)) == 1
    assert db.get(Seat, seat).status == "reserved"


def test_one_buyer_parallel_reservations_on_different_seats_no_deadlock(client, org, buyer):
    """Regression (review on PR #3): one buyer, parallel holds on DIFFERENT seats with different keys.

    Each request's INSERT into idempotency_keys takes FOR KEY SHARE on the user's row (foreign key check).
    The user lock used to be FOR UPDATE, which conflicts with KEY SHARE -> two requests waited for each
    other -> PostgreSQL "deadlock detected" -> 500. With FOR NO KEY UPDATE there is no deadlock, and the
    max-4 rule still holds exactly because one user's reservations still run one after another.
    """
    event = create_event(client, org)
    ids = seat_ids(client, event["id"])[:6]

    def attempt(seat):
        return reserve(client, buyer, seat)

    for _ in range(10):  # the race is timing-dependent, so repeat it
        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(attempt, ids))
        codes = sorted(r.status_code for r in responses)
        assert codes == [201, 201, 201, 201, 400, 400], codes
        for r in responses:  # free the 4 holds for the next round
            if r.status_code == 201:
                assert client.delete(f"/api/v1/reservations/{r.json()['id']}", headers=buyer).status_code == 200


def test_parallel_orders_for_one_reservation_create_one_order(client, org, buyer, db):
    event = create_event(client, org)
    res_id = reserve(client, buyer, seat_ids(client, event["id"])[0]).json()["id"]

    def attempt(_):
        return client.post("/api/v1/orders", headers={**buyer, **key()}, json={"reservation_id": res_id}).status_code

    with ThreadPoolExecutor(max_workers=10) as pool:
        codes = list(pool.map(attempt, range(10)))
    assert codes.count(201) == 1 and codes.count(409) == 9, codes
    assert db.scalar(select(func.count()).select_from(Order)) == 1


# ---------- idempotency (CONTRACT.md 3.3) ----------

def test_same_key_same_body_returns_stored_response(client, org, buyer, db):
    event = create_event(client, org)
    seat = seat_ids(client, event["id"])[0]
    k = {"Idempotency-Key": "retry-123"}
    r1 = reserve(client, buyer, seat, k)
    r2 = reserve(client, buyer, seat, k)  # e.g. client retried after a timeout
    assert r1.status_code == r2.status_code == 201
    assert r1.json() == r2.json()
    assert db.scalar(select(func.count()).select_from(Reservation)) == 1


def test_same_key_different_body_is_422(client, org, buyer):
    event = create_event(client, org)
    ids = seat_ids(client, event["id"])
    k = {"Idempotency-Key": "reused"}
    assert reserve(client, buyer, ids[0], k).status_code == 201
    r = reserve(client, buyer, ids[1], k)
    assert r.status_code == 422 and "different body" in r.json()["detail"]


def test_ten_parallel_requests_same_key_one_reservation(client, org, buyer, db):
    event = create_event(client, org)
    seat = seat_ids(client, event["id"])[0]
    k = {"Idempotency-Key": "parallel-key"}

    def attempt(_):
        r = reserve(client, buyer, seat, k)
        return r.status_code, r.json()

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(attempt, range(10)))

    assert all(code == 201 for code, _ in results), results
    assert len({body["id"] for _, body in results}) == 1  # everybody got the SAME reservation
    assert db.scalar(select(func.count()).select_from(Reservation)) == 1


def test_failed_request_does_not_burn_the_key(client, org, buyer):
    """A business error (409) rolls the key back too, so the client can retry with the same key later."""
    event = create_event(client, org)
    seat = seat_ids(client, event["id"])[0]
    other = register_and_login(client, "other@test.kz")
    res_id = reserve(client, other, seat).json()["id"]

    k = {"Idempotency-Key": "try-again"}
    assert reserve(client, buyer, seat, k).status_code == 409
    client.delete(f"/api/v1/reservations/{res_id}", headers=other)
    assert reserve(client, buyer, seat, k).status_code == 201


def test_order_idempotency(client, org, buyer, db):
    event = create_event(client, org)
    res_id = reserve(client, buyer, seat_ids(client, event["id"])[0]).json()["id"]
    k = {"Idempotency-Key": "pay-once"}
    r1 = client.post("/api/v1/orders", headers={**buyer, **k}, json={"reservation_id": res_id})
    r2 = client.post("/api/v1/orders", headers={**buyer, **k}, json={"reservation_id": res_id})
    assert r1.status_code == r2.status_code == 201 and r1.json() == r2.json()
    assert db.scalar(select(func.count()).select_from(Order)) == 1
