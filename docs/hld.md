# High-Level Design (HLD)

![HLD diagram](diagrams/hld.svg)

## Components

| Component | Technology | Replicas | Responsibility |
|---|---|---|---|
| Load balancer | nginx 1.27 | 1 | Single entry point on `:8080`. Round-robin across API replicas, passive health checks (`max_fails=1, fail_timeout=10s`), retries a failed request on the next replica (`proxy_next_upstream`). Re-resolves the `api` DNS name every 5 s, so restarted or scaled replicas are picked up. |
| API | FastAPI + uvicorn | 3 (2 workers each) | Stateless: authentication is a signed JWT, so any replica can serve any request and a replica can die without losing sessions. Modules: Auth/RBAC, Events & Orders, Tickets & Stats. |
| Database | PostgreSQL 16 | 1 | Single source of truth. Concurrency control with `SELECT … FOR UPDATE` row locks and partial UNIQUE indexes (one active reservation and one paid order per seat). Stores idempotency keys. |
| Cache | Redis 7 | 1 | Short-lived read cache (admin stats, 30 s TTL). Not a source of truth: losing it only costs a cache miss. |
| Object storage | MinIO (S3 API) | 1 | Ticket PDFs with QR codes (bucket `tickets`). |
| Worker | Python process | 2 | Background job: issues tickets for paid orders (`FOR UPDATE SKIP LOCKED`, so two workers never take the same order), voids tickets of refunded orders, writes notifications and the audit log. |
| Migrate | Alembic | one-shot | Applies migrations and seed data once, before any API replica starts, so replicas never race on schema changes. |

## Startup order

Enforced with `depends_on` conditions and healthchecks in `docker-compose.yml`:

```mermaid
flowchart LR
    pg[(postgres<br/>healthy)] --> migrate[migrate<br/>completed successfully]
    redis[(redis<br/>healthy)] --> api
    minio[(minio<br/>healthy)] --> api
    migrate --> api[api x3<br/>healthy]
    api --> nginx[nginx]
```

## Main request flow: buying a seat

```mermaid
sequenceDiagram
    participant C as Client
    participant N as nginx
    participant A as api (any replica)
    participant P as PostgreSQL
    participant W as worker
    participant M as MinIO

    C->>N: POST /api/v1/reservations (JWT, Idempotency-Key)
    N->>A: round-robin
    A->>P: BEGIN; insert idempotency key; SELECT seat FOR UPDATE
    A->>P: insert reservation (10 min), seat = reserved; COMMIT
    A-->>C: 201 reservation
    C->>N: POST /api/v1/orders (Idempotency-Key)
    N->>A: round-robin (maybe another replica)
    A->>P: lock reservation + seat, create order, seat = sold; COMMIT
    A-->>C: 201 order (paid)
    W->>P: SELECT paid orders without ticket FOR UPDATE SKIP LOCKED
    W->>M: upload ticket PDF + QR
    W->>P: insert ticket + notification; COMMIT
    C->>N: GET /api/v1/tickets/me
```

## Failure behaviour

| Failure | Expected effect | Why | Verified |
|---|---|---|---|
| One API replica stops | No failed requests | nginx retries on the next replica and stops sending traffic to the dead one for 10 s | Yes: `docker stop` of one replica during 30 requests → 30/30 OK, run twice |
| PostgreSQL restarts | `/health` returns 503 for a few seconds, then recovers | `pool_pre_ping` drops dead connections; writes are refused rather than risking an inconsistent sale (CP) | To be verified in fault-injection tests |
| Redis down | Stats are computed from PostgreSQL directly | cache is optional | To be verified (tickets module) |
| One worker stops | The other worker keeps issuing tickets | `SKIP LOCKED` work sharing; UNIQUE `tickets.order_id` prevents duplicates after a crash | To be verified (tickets module) |
| Client retries after a timeout | Same response, no second reservation/order | `Idempotency-Key` stored in the same transaction as the business write | To be verified (orders module tests) |
