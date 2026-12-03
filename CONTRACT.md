# CONTRACT.md — Team agreement for the Event Ticketing Backend

> **Give this whole file to your AI assistant before asking it to write code.**
> It defines the exact tables, endpoints and conventions so that the three modules
> written by three people fit together without conflicts.

| Module | Owner | Folder | Tables | Migration | Branch |
|---|---|---|---|---|---|
| Auth, RBAC, gateway, infra | **Aldiyar** | `app/modules/auth` | `roles`, `users` | `0001_users_roles` (done) | `feature/skeleton-auth` |
| Events, seats, reservations, orders | **Zhalaladin** | `app/modules/orders` | `venues`, `events`, `seats`, `reservations`, `orders`, `idempotency_keys` | `0002_orders` | `feature/orders` |
| Tickets, notifications, worker, cache | **Aiday** | `app/modules/tickets` | `tickets`, `notifications`, `audit_log` | `0003_tickets` | `feature/tickets` |

---

## 1. Rules everyone follows

1. **Stack:** Python 3.12, FastAPI, SQLAlchemy 2.0 (sync, `Mapped[...]` style), Alembic, PostgreSQL 16, Redis 7, MinIO, pytest. Do not add another framework or an async ORM.
2. **Only touch your own folder**, your own migration file and your own test file. Shared files you may touch with **one line only**:
   - `app/db/models.py` — import your models module.
   - `app/main.py` — `include_router` for your routers.
   - `app/seed.py` — call your seed function.
   - `docker-compose.yml` — Aiday adds the `worker` service.
   - `requirements.txt` — add a library if you really need it.
3. **Never push to `main`.** Work on your branch → open a Pull Request → a teammate reviews → merge.
   Review rotation: Aldiyar reviews Zhalaladin, Zhalaladin reviews Aiday, Aiday reviews Aldiyar.
4. **Money** is stored as `INTEGER` tenge (`price_kzt`, `amount_kzt`). Never floats.
5. **Time** is always `DateTime(timezone=True)` and UTC (`datetime.now(timezone.utc)`).
6. **Errors:** raise `fastapi.HTTPException(status, "message")` → response `{"detail": "message"}`.
   Status codes: `400` business rule broken · `401` no/invalid token · `403` wrong role / not owner ·
   `404` not found · `409` conflict (seat taken, duplicate) · `422` validation (Pydantic does this).
7. **Validation:** every request body is a Pydantic model with `Field(...)` limits (lengths, `gt=0`, etc.).
8. **All API paths start with `/api/v1/`.** Everything is in English (code, comments, docs).
9. **Tests run against real PostgreSQL** (database `tickets_test`, see §6). No SQLite, no mocks of the DB.
10. **Never fabricate test output or benchmark numbers.** Only paste results of commands you really ran.

---

## 2. What already exists (Aldiyar's skeleton)

```
app/
  main.py              FastAPI app, /health, router registration
  seed.py              idempotent seed (admin user)
  core/config.py       settings from env vars (DATABASE_URL, REDIS_URL, MINIO_*, JWT_*)
  core/security.py     bcrypt + JWT
  core/deps.py         get_current_user, require_roles(...)   <-- use these
  db/base.py           Base, TimestampMixin (created_at)
  db/session.py        engine, SessionLocal, get_db           <-- use get_db
  db/models.py         model registry (add your import here)
  modules/auth/        users, roles, /auth and /admin/users endpoints
alembic/versions/0001_users_roles.py
tests/conftest.py      client, db, admin_headers fixtures + register_and_login() helper
docker-compose.yml     postgres, redis, minio, migrate, api x3, nginx
infra/nginx/nginx.conf load balancer
```

**Roles:** `buyer` (buys tickets), `organizer` (creates events, checks tickets at the door), `admin` (everything).

**How to protect an endpoint:**

```python
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from app.core.deps import get_current_user, require_roles
from app.db.session import get_db
from app.modules.auth.models import User

router = APIRouter(prefix="/api/v1/events", tags=["events"])

@router.post("", status_code=201)
def create_event(body: EventIn,
                 user: User = Depends(require_roles("organizer", "admin")),
                 db: Session = Depends(get_db)):
    ...  # user.id, user.role.name are available
```

`users.id` is an `INTEGER`. Foreign keys to users: `sa.ForeignKey("users.id", ondelete="RESTRICT")`.

---

## 3. Zhalaladin — events, seats, reservations, orders

### 3.1 Tables (migration `alembic/versions/0002_orders.py`, `revision = "0002_orders"`, `down_revision = "0001_users_roles"`)

**`venues`**
| column | type | constraints |
|---|---|---|
| id | Integer | PK |
| name | String(150) | NOT NULL |
| city | String(80) | NOT NULL |
| address | String(255) | NOT NULL |
| created_by | Integer | FK users.id, NOT NULL |
| created_at | timestamptz | default now() |
UNIQUE (`name`, `city`). Index on `city`.

**`events`**
| column | type | constraints |
|---|---|---|
| id | Integer | PK |
| venue_id | Integer | FK venues.id, NOT NULL |
| organizer_id | Integer | FK users.id, NOT NULL |
| title | String(200) | NOT NULL |
| description | Text | NULL |
| category | String(40) | NOT NULL — `concert` / `sport` / `standup` / `theatre` / `other` (CHECK) |
| starts_at | timestamptz | NOT NULL |
| status | String(16) | NOT NULL default `draft` — CHECK in (`draft`,`published`,`cancelled`) |
| created_at | timestamptz | default now() |
Indexes: (`status`, `starts_at`), `venue_id`, `organizer_id`.

**`seats`** — generated automatically when an event is created
| column | type | constraints |
|---|---|---|
| id | Integer | PK |
| event_id | Integer | FK events.id ON DELETE CASCADE, NOT NULL |
| section | String(20) | NOT NULL (e.g. `VIP`, `A`) |
| row_label | String(5) | NOT NULL |
| seat_number | Integer | NOT NULL, CHECK > 0 |
| price_kzt | Integer | NOT NULL, CHECK > 0 |
| status | String(16) | NOT NULL default `available` — CHECK in (`available`,`reserved`,`sold`) |
UNIQUE (`event_id`, `section`, `row_label`, `seat_number`). Index (`event_id`, `status`).

**`reservations`** — a seat held for one buyer for 10 minutes
| column | type | constraints |
|---|---|---|
| id | Integer | PK |
| seat_id | Integer | FK seats.id, NOT NULL |
| user_id | Integer | FK users.id, NOT NULL |
| status | String(16) | NOT NULL default `active` — CHECK in (`active`,`converted`,`expired`,`cancelled`) |
| expires_at | timestamptz | NOT NULL |
| created_at | timestamptz | default now() |
**Partial UNIQUE index** on (`seat_id`) `WHERE status = 'active'` → the database itself forbids two active holds on one seat (safety net under the row lock). Index on `user_id`.

**`orders`**
| column | type | constraints |
|---|---|---|
| id | Integer | PK |
| user_id | Integer | FK users.id, NOT NULL |
| reservation_id | Integer | FK reservations.id, NOT NULL, UNIQUE |
| seat_id | Integer | FK seats.id, NOT NULL |
| amount_kzt | Integer | NOT NULL, CHECK > 0 |
| status | String(16) | NOT NULL default `paid` — CHECK in (`paid`,`refunded`) |
| created_at | timestamptz | default now() |
| refunded_at | timestamptz | NULL |
**Partial UNIQUE index** on (`seat_id`) `WHERE status = 'paid'` → a seat can be sold only once. Index on `user_id`.
(Payment is simulated: creating an order = successful payment.)

**`idempotency_keys`**
| column | type | constraints |
|---|---|---|
| user_id | Integer | FK users.id, NOT NULL |
| key | String(64) | NOT NULL |
| endpoint | String(100) | NOT NULL (e.g. `POST /api/v1/orders`) |
| request_hash | String(64) | NOT NULL (sha256 of the JSON body) |
| response_code | Integer | NOT NULL |
| response_body | JSONB | NOT NULL |
| created_at | timestamptz | default now() |
PRIMARY KEY (`user_id`, `key`).

### 3.2 Endpoints

| # | Method & path | Who | Notes |
|---|---|---|---|
| 1 | `POST /api/v1/venues` | organizer, admin | 409 if (name, city) exists |
| 2 | `GET /api/v1/venues?city=` | anyone | |
| 3 | `POST /api/v1/events` | organizer, admin | body: `venue_id, title, description?, category, starts_at` (must be in the future), `sections: [{name, rows, seats_per_row, price_kzt}]` (max 26 rows × 50 seats per section). Creates the event as `draft` and generates all seats (rows labelled A, B, C…). Returns event with `total_seats`. |
| 4 | `GET /api/v1/events?city=&category=&date_from=&date_to=&q=&limit=&offset=` | anyone | only `published` events; `q` searches title (ILIKE); `limit` ≤ 100; each item includes `available_seats` count and `min_price_kzt` |
| 5 | `GET /api/v1/events/{id}` | anyone | draft events → 404 unless owner/admin |
| 6 | `PATCH /api/v1/events/{id}/status` | event's organizer or admin | body `{status}`; allowed transitions: `draft→published`, `draft→cancelled`, `published→cancelled`. Anything else → 400. Not owner → 403. |
| 7 | `GET /api/v1/events/{id}/seats?status=` | anyone | seat map |
| 8 | `POST /api/v1/reservations` | buyer | header **`Idempotency-Key` required** (400 if missing). Body `{seat_id}`. Event must be `published` and in the future. → 201 `{id, seat_id, status, expires_at}`. Seat taken → **409**. Max 4 active reservations per user → 400. |
| 9 | `DELETE /api/v1/reservations/{id}` | owner of the reservation | → `cancelled`, seat back to `available` |
| 10 | `POST /api/v1/orders` | buyer | header **`Idempotency-Key` required**. Body `{reservation_id}`. Reservation must be own, `active`, not expired (expired → 409). → reservation `converted`, seat `sold`, order `paid`, 201. |
| 11 | `GET /api/v1/orders/me` | logged in | own orders, newest first |
| 12 | `POST /api/v1/orders/{id}/cancel` | owner of the order | refund allowed only until **24 h before** `starts_at` (else 400); → order `refunded`, `refunded_at` set, seat back to `available` |

### 3.3 Concurrency — the core of the project (must be explained at the defense)

**Reserve a seat (`POST /reservations`), in ONE transaction:**
1. `SELECT ... FROM seats WHERE id = :seat_id FOR UPDATE` — row lock; a second concurrent request for the same seat **waits** here.
2. If `seat.status == 'reserved'` and its active reservation has `expires_at < now()` → mark that reservation `expired` and treat the seat as available (lazy expiry).
3. If the seat is not available → 409.
4. Insert reservation (`expires_at = now + 10 min`), set `seat.status = 'reserved'`, commit.
The partial unique index on `reservations(seat_id) WHERE status='active'` is a second line of defence: catch `IntegrityError` → 409.

**Idempotency (`POST /reservations` and `POST /orders`), in the SAME transaction as the business operation:**
1. Read `Idempotency-Key` header (1–64 chars). Compute `request_hash = sha256(canonical JSON body)`.
2. `INSERT INTO idempotency_keys ... ON CONFLICT (user_id, key) DO NOTHING RETURNING key`.
   - If the insert happened → do the business operation, then `UPDATE` the row with the real `response_code` and `response_body`, commit, return.
   - If it conflicted → the key was used before: `SELECT` the stored row. If `request_hash` differs → **422** "Idempotency-Key reused with a different body". Otherwise return the **stored** `response_code` + `response_body` unchanged (no second reservation/order).
3. Why this is safe under concurrency: if two requests with the same key arrive at the same time, PostgreSQL makes the second `INSERT ... ON CONFLICT` **wait** until the first transaction commits, then it sees the conflict and returns the stored response. On a business error (409/400) roll back everything, including the key, so the client may retry.
   (Insert the row first with `response_code = 0, response_body = '{}'`, then update it before commit.)

### 3.4 Tests — `tests/test_orders.py`
Must include at least:
- unit tests for pure logic (status transitions, refund-deadline rule, section → seats generation);
- integration tests for every endpoint above, including 403/404/409/422 cases;
- **concurrency test:** 50 buyers (`ThreadPoolExecutor(max_workers=50)`) reserve the same seat at once → exactly **1** × 201 and **49** × 409;
- **idempotency test:** same key + same body twice → same response, only one row in `reservations`; same key + different body → 422; 10 parallel requests with the same key → one reservation.
Use helpers from `tests/conftest.py`: `register_and_login(client, email, role)`, fixtures `client`, `db`, `admin_headers`.

### 3.5 Seed — add `seed_events(db)` to `app/seed.py`
One organizer `organizer@tickets.kz` / `OrganizerPass123!`, one venue in Almaty, two published events with ~100 seats each. Must be idempotent (check before insert).

### 3.6 Order of work
1. **First, a small PR within ~1 hour:** `app/modules/orders/models.py` + migration `0002_orders` + import in `app/db/models.py`. Aiday's tables reference `orders`, so merge this early.
2. Then the endpoints, concurrency and idempotency, tests, seed.

---

## 4. Aiday — tickets, notifications, worker, cache, fault tolerance

### 4.1 Tables (migration `alembic/versions/0003_tickets.py`, `revision = "0003_tickets"`, `down_revision = "0002_orders"`)

**`tickets`**
| column | type | constraints |
|---|---|---|
| id | Integer | PK |
| order_id | Integer | FK orders.id, NOT NULL, **UNIQUE** (one ticket per order — the worker can never issue two) |
| code | String(36) | NOT NULL, UNIQUE (uuid4, encoded in the QR) |
| object_key | String(255) | NOT NULL (MinIO path `tickets/{order_id}.pdf`) |
| status | String(16) | NOT NULL default `valid` — CHECK in (`valid`,`used`,`void`) |
| issued_at | timestamptz | default now() |
| used_at | timestamptz | NULL |

**`notifications`**
| column | type | constraints |
|---|---|---|
| id | Integer | PK |
| user_id | Integer | FK users.id, NOT NULL |
| type | String(40) | NOT NULL (`ticket_issued`, `order_refunded`) |
| message | String(500) | NOT NULL |
| is_read | Boolean | NOT NULL default false |
| created_at | timestamptz | default now() |
Index (`user_id`, `created_at`).

**`audit_log`**
| column | type | constraints |
|---|---|---|
| id | Integer | PK |
| actor_id | Integer | FK users.id, NULL (NULL = system/worker) |
| action | String(50) | NOT NULL (`ticket.issued`, `ticket.used`, `ticket.voided`) |
| entity | String(40) | NOT NULL |
| entity_id | Integer | NOT NULL |
| details | JSONB | NOT NULL default '{}' |
| created_at | timestamptz | default now() |
Index (`entity`, `entity_id`).

### 4.2 Background worker — `app/worker.py` (new compose service `worker`, 2 replicas)
Runs `python -m app.worker`, loops every 2 seconds. **Fully decoupled from Zhalaladin's code: it only reads the `orders` table.**
1. **Issue tickets:** in a transaction,
   `SELECT o.* FROM orders o LEFT JOIN tickets t ON t.order_id = o.id WHERE o.status='paid' AND t.id IS NULL ORDER BY o.id LIMIT 10 FOR UPDATE OF o SKIP LOCKED`.
   For each: generate PDF with QR code (`reportlab` + `qrcode`), upload to MinIO bucket `tickets`, insert `tickets` row + `notifications` row (`ticket_issued`) + `audit_log` row, commit.
   `SKIP LOCKED` lets 2 worker replicas run in parallel without processing the same order; the UNIQUE `order_id` guarantees at most one ticket even after a crash/retry.
2. **Void tickets of refunded orders:** orders `refunded` whose ticket is `valid` → ticket `void` + notification `order_refunded` + audit row.
3. Create the MinIO bucket on start if it does not exist. If MinIO/DB is down, log the error and retry on the next loop — never crash.

This is **eventual consistency**: the ticket appears 1–3 s after payment. That is a deliberate PACELC choice (see §4.5).

### 4.3 Endpoints

| # | Method & path | Who | Notes |
|---|---|---|---|
| 13 | `GET /api/v1/tickets/me` | logged in | own tickets (join orders.user_id) |
| 14 | `GET /api/v1/tickets/{id}/download` | ticket owner | streams the PDF from MinIO (`application/pdf`); other user → 403 |
| 15 | `POST /api/v1/tickets/verify` | organizer, admin | body `{code}`; `valid` → `used` + `used_at` (use `SELECT ... FOR UPDATE`), 200; already used → **409**; void → 400; unknown → 404. Two parallel scans of one code → exactly one 200. |
| 16 | `GET /api/v1/notifications/me` | logged in | newest first; `PATCH /api/v1/notifications/{id}/read` marks read |
| 17 | `GET /api/v1/admin/stats` | admin | per event: seats total/sold/reserved, revenue. **Cached in Redis 30 s** (`cache:admin:stats`), response has `"cached": true/false` |
| 18 | `GET /api/v1/admin/audit-log?entity=&limit=` | admin | |

### 4.4 Tests — `tests/test_tickets.py`
- unit: PDF/QR generation returns bytes; status rules for verify;
- integration: call the worker's `process_once(db)` function directly (no sleeping loop in tests), then check ticket + notification exist; download returns PDF; verify twice → 200 then 409; parallel verify → exactly one 200; refunded order → ticket void; stats cache hit/miss.
- For MinIO in tests either use the real MinIO from compose (`localhost:9000` — add port to compose) or inject a fake storage object; document which.

### 4.5 Fault tolerance & distributed-systems evidence (Aiday leads, everyone helps)
- `scripts/fault_injection.ps1` / `.sh`: while a loop of requests runs, `docker stop` one `api` replica → requests keep succeeding via nginx; `docker restart` postgres → API returns 503 on `/health` for a few seconds then recovers; kill a `worker` → the other one keeps issuing tickets.
- Load test `loadtest/` with **k6** or **Locust**: "sales opening" — 200 virtual users try to buy seats of one event. Report RPS, p95 latency, error rate, and prove sold seats count == orders count (no double sale). Save real output to `docs/benchmarks.md`.
- `docs/cap-pacelc.md`: purchase path is **CP / PC-EC** (single PostgreSQL primary, row locks, we prefer refusing a request over selling a seat twice); ticket issuing and admin stats are **EL** (async worker, 30 s Redis cache — fast but slightly stale).

---

## 5. Shared file edits (one line each)

```python
# app/db/models.py
from app.modules.orders import models as orders_models    # Zhalaladin
from app.modules.tickets import models as tickets_models  # Aiday

# app/main.py
from app.modules.orders.router import router as orders_router      # + include_router
from app.modules.tickets.router import router as tickets_router    # + include_router
```

---

## 6. Running locally

```powershell
docker compose up --build -d          # whole stack; API at http://localhost:8080/docs
python -m venv .venv; .venv\Scripts\activate
pip install -r requirements.txt
pytest --cov=app                      # uses postgres on localhost:5433, db tickets_test
```

New migration: write it by hand or `alembic revision --autogenerate -m "..."` (then fix `revision`/`down_revision` to the names in this contract). Check it with `docker compose run --rm migrate`.

---

## 7. Prompt to start your AI

> I am working on a team project. Read CONTRACT.md fully. I own the **<Orders | Tickets>** module.
> Write only the files listed for my module in CONTRACT.md, follow its tables, endpoints, status codes
> and concurrency rules exactly, reuse `get_db`, `get_current_user`, `require_roles` and the test
> fixtures from `tests/conftest.py`. Explain every decision so I can defend it orally.
