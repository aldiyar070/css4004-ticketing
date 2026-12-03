# Low-Level Design — Orders module

Owner: Zhalaladin. Code: `app/modules/orders/`. Tables: see [ERD](erd.md).

## 1. Code structure

```mermaid
flowchart TB
    client([HTTP client]) --> router
    subgraph orders["app/modules/orders"]
        router["router.py<br/>12 endpoints, roles, Idempotency-Key header"]
        schemas["schemas.py<br/>Pydantic models, Field limits"]
        service["service.py<br/>business rules, locks, run_idempotent()"]
        models["models.py<br/>SQLAlchemy tables"]
    end
    deps["app/core/deps.py<br/>get_current_user, require_roles"]
    session["app/db/session.py<br/>get_db (one session per request)"]
    router --> schemas
    router --> deps
    router --> session
    router --> service
    service --> models
    models --> pg[(PostgreSQL)]
```

* **router.py** is thin: it validates input (Pydantic), checks the role, and calls one service function.
* **service.py** holds every rule. Pure functions (`can_transition`, `refund_allowed`, `generate_seats`,
  `request_hash`) have no database access and are unit-tested directly.
* All API replicas are stateless; every guarantee below comes from PostgreSQL, so it holds across replicas.

## 2. Endpoints

| # | Method & path | Roles | Success | Errors |
|---|---|---|---|---|
| 1 | `POST /api/v1/venues` | organizer, admin | 201 | 409 same name + city, 422 |
| 2 | `GET /api/v1/venues?city=` | anyone | 200 | |
| 3 | `POST /api/v1/events` | organizer, admin | 201, event `draft` + all seats | 404 venue, 422 (past date, > 26 rows, > 50 seats/row) |
| 4 | `GET /api/v1/events?city&category&date_from&date_to&q&limit&offset` | anyone | 200, published only, `available_seats`, `min_price_kzt` | 422 `limit > 100` |
| 5 | `GET /api/v1/events/{id}` | anyone | 200 | 404 (draft is hidden unless owner/admin) |
| 6 | `PATCH /api/v1/events/{id}/status` | event owner, admin | 200 | 400 transition, 403 not owner, 404 |
| 7 | `GET /api/v1/events/{id}/seats?status=` | anyone | 200 seat map | 404 |
| 8 | `POST /api/v1/reservations` + `Idempotency-Key` | buyer | 201 | 400 no key / max 4 / event closed, 404 seat, 409 taken, 422 key reused |
| 9 | `DELETE /api/v1/reservations/{id}` | reservation owner | 200 `cancelled` | 400 not active, 403, 404 |
| 10 | `POST /api/v1/orders` + `Idempotency-Key` | buyer | 201 order `paid` | 400 no key, 403, 404, 409 expired / not active, 422 |
| 11 | `GET /api/v1/orders/me` | logged in | 200 newest first | 401 |
| 12 | `POST /api/v1/orders/{id}/cancel` | order owner | 200 `refunded` | 400 already refunded / < 24 h before event, 403, 404 |

## 3. State machines

**Event**

```mermaid
stateDiagram-v2
    [*] --> draft: POST /events
    draft --> published: PATCH status
    draft --> cancelled: PATCH status
    published --> cancelled: PATCH status
    cancelled --> [*]
```

**Seat** (changes only while the seat row is locked `FOR UPDATE`)

```mermaid
stateDiagram-v2
    [*] --> available: event created
    available --> reserved: POST /reservations
    reserved --> available: DELETE /reservations or hold expired (lazy)
    reserved --> sold: POST /orders
    sold --> available: POST /orders/{id}/cancel (refund)
```

**Reservation** and **Order**

```mermaid
stateDiagram-v2
    direction LR
    state Reservation {
        [*] --> active: 10 min hold
        active --> converted: order created
        active --> cancelled: DELETE
        active --> expired: next buyer finds expires_at in the past
    }
    state Order {
        [*] --> paid: simulated payment
        paid --> refunded: until 24 h before the event
    }
```

## 4. Reserving a seat — one transaction

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant A as API replica
    participant P as PostgreSQL

    C->>A: POST /reservations {seat_id} + Idempotency-Key
    A->>P: BEGIN
    A->>P: INSERT INTO idempotency_keys ... ON CONFLICT DO NOTHING RETURNING key
    Note over P: FK check takes FOR KEY SHARE on users row
    A->>P: SELECT users WHERE id = me FOR NO KEY UPDATE
    Note over A,P: one user's reservations run one by one (max 4 rule)
    A->>P: count my active, not expired reservations
    A->>P: SELECT seats WHERE id = seat_id FOR UPDATE
    Note over A,P: a concurrent request for the same seat WAITS here
    alt seat reserved but its hold expired
        A->>P: UPDATE reservation SET status = expired, seat = available
    end
    alt seat not available
        A->>P: ROLLBACK (the key is rolled back too)
        A-->>C: 409 Seat is not available
    else seat available
        A->>P: INSERT reservation (active, expires_at = now + 10 min)
        A->>P: UPDATE seat SET status = reserved
        A->>P: UPDATE idempotency_keys SET response_code = 201, response_body = ...
        A->>P: COMMIT
        A-->>C: 201 {id, seat_id, status, expires_at}
    end
```

Two lines of defence against a double hold:
1. **Row lock** `SELECT ... FOR UPDATE` on the seat — concurrent requests are queued.
2. **Partial UNIQUE index** `reservations(seat_id) WHERE status = 'active'` — if the code had a bug,
   the database still rejects a second active hold (`IntegrityError` → `409`).

Buying (`POST /orders`) works the same way: lock the seat, re-read the reservation `FOR UPDATE`,
check it is own / active / not expired, then reservation → `converted`, seat → `sold`, order → `paid`,
protected by the partial UNIQUE index `orders(seat_id) WHERE status = 'paid'`.

## 5. Idempotency-Key

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant P as PostgreSQL

    C->>A: POST /orders, key K, body B
    A->>P: INSERT key K, hash(B), code 0 ... ON CONFLICT DO NOTHING
    P-->>A: inserted
    A->>P: create order ... UPDATE key K SET code 201, body = order
    A->>P: COMMIT
    A--xC: 201 lost (network timeout)
    C->>A: retry: POST /orders, key K, body B
    A->>P: INSERT key K ... ON CONFLICT DO NOTHING
    P-->>A: conflict, nothing inserted
    A->>P: SELECT stored row for K
    alt same hash
        A-->>C: stored 201 + same order (no second order)
    else different body
        A-->>C: 422 Idempotency-Key reused with a different body
    end
```

* The key row and the business change are in **one transaction** — both are saved or neither.
* Two requests with the same key **at the same time**: the second `INSERT` waits for the first
  transaction (primary key conflict), then sees the stored row and returns the same response.
* A business error (400/403/404/409) rolls back the key too, so the client may retry with the same key.

## 6. Lock order and the deadlock found in review

Every transaction takes locks in the same order: **user → seat → reservation / order**.
If two transactions always lock in the same order, neither can hold what the other needs while
waiting for what the other holds, so there is no cycle.

**Bug found by Aldiyar in review of PR #3.** One buyer reserved two different seats in parallel.
The user lock was `FOR UPDATE`, and it conflicted with a lock PostgreSQL takes implicitly:

```mermaid
sequenceDiagram
    participant A as Request A (seat 1)
    participant P as users row (buyer)
    participant B as Request B (seat 2)

    A->>P: INSERT idempotency key -> FK check -> FOR KEY SHARE (granted)
    B->>P: INSERT idempotency key -> FK check -> FOR KEY SHARE (granted, shares with A)
    A->>P: FOR UPDATE -> conflicts with B's KEY SHARE -> A waits for B
    B->>P: FOR UPDATE -> conflicts with A's KEY SHARE -> B waits for A
    Note over A,B: cycle: PostgreSQL aborts one transaction, "deadlock detected", HTTP 500
```

| Lock (weakest → strongest) | Conflicts with KEY SHARE? | Conflicts with itself? |
|---|---|---|
| `FOR KEY SHARE` (taken by FK checks) | no | no |
| `FOR NO KEY UPDATE` (the fix) | **no** | **yes** |
| `FOR UPDATE` (before the fix) | **yes** | yes |

**Fix:** `with_for_update(key_share=True)` → `FOR NO KEY UPDATE`. It does not wait for the KEY SHARE locks,
so the cycle cannot form, but two requests of one user still exclude each other, so "max 4 active
reservations" stays exact.

**Proof:** regression test `test_one_buyer_parallel_reservations_on_different_seats_no_deadlock`
(6 parallel holds × 10 rounds → always 4 × 201 and 2 × 400) failed with `DeadlockDetected` on the old
code and passes after the fix. Through nginx on 3 replicas, 20 rounds × 6 requests → 80 × 201, 40 × 400,
no 500, and `pg_stat_database.deadlocks = 0` for the `tickets` database.

## 7. Verified results

| Check | Result |
|---|---|
| `pytest` (whole project) | 45 passed |
| Orders coverage | models 100%, router 100%, schemas 99%, service 97% |
| 50 buyers, same seat, `ThreadPoolExecutor(50)` | 1 × 201, 49 × 409, one row in `reservations` |
| 30 buyers, same seat, through nginx → 3 replicas | 1 × 201, 29 × 409, served by 3 replicas (10 each) |
| 10 parallel requests, same Idempotency-Key | all 201 with the same reservation, one row |
| Migration `0002_orders` | upgrade, downgrade to `0001_users_roles`, upgrade again — OK |

## 8. Known limitation

Expiry is lazy: a seat whose 10-minute hold has expired still shows `reserved` in the seat map and is not
counted in `available_seats` until the next buyer tries to reserve it (then it is released in the same
transaction). Buying is always correct; only the displayed counts can lag.
