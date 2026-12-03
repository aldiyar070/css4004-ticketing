# Event Ticketing Backend — CSS4004 Distributed Systems

A distributed backend for selling tickets to concerts and sports events in Kazakhstan.
The core problem: when sales open, many buyers try to buy **the same seat at the same moment** —
every seat must be sold **exactly once**, purchases must be **safe to retry**, and the service must
**keep working when a node fails**.

**Team:** Aldiyar (auth, gateway, infrastructure) · Zhalaladin (events, seats, orders) · Aiday (tickets, worker, fault tolerance)
Module ownership, tables and API contract: [CONTRACT.md](CONTRACT.md)

---

## Quick start (one command)

Requirements: Docker Desktop (Compose v2), Git.

```bash
git clone <repo-url> css4004-ticketing
cd css4004-ticketing
docker compose up --build
```

No `.env` is needed for local runs (safe defaults are built in; see `.env.example`).

| What | URL |
|---|---|
| API through the load balancer | http://localhost:8080 |
| Swagger / OpenAPI UI | http://localhost:8080/docs |
| OpenAPI JSON | http://localhost:8080/openapi.json |
| Health (shows which replica answered) | http://localhost:8080/health |
| MinIO console | http://localhost:9001 (minioadmin / minioadmin123) |

Seeded admin account: `admin@tickets.kz` / `AdminPass123!`

Stop: `docker compose down` · Reset all data: `docker compose down -v`

---

## Architecture

```
                 ┌──────────────────────────┐
  client ──────► │ nginx :8080 (least_conn, │
                 │ retries, passive health) │
                 └─────┬────────┬────────┬──┘
                       ▼        ▼        ▼
                    api #1   api #2   api #3      FastAPI, stateless (JWT), 2 uvicorn workers each
                       │        │        │
         ┌─────────────┼────────┴────────┼─────────────┐
         ▼             ▼                 ▼             ▼
    PostgreSQL 16    Redis 7          MinIO         worker x2
   (source of truth, (cache)      (ticket PDFs)   (issues tickets,
    row locks, unique                              SKIP LOCKED)
    constraints)
         ▲
     migrate (one-shot: alembic upgrade head + seed, runs before the api starts)
```

Startup order is enforced with `depends_on` + healthchecks:
`postgres, redis, minio healthy` → `migrate` completes successfully → `api ×3` healthy → `nginx`.

Every response has an `X-Served-By` header with the replica's container id, so load balancing is visible:

```powershell
1..6 | % { (Invoke-WebRequest http://localhost:8080/health -UseBasicParsing).Headers["X-Served-By"] }
```

## Tech stack

Python 3.12 · FastAPI · SQLAlchemy 2.0 · Alembic · PostgreSQL 16 · Redis 7 · MinIO · nginx · Docker Compose · pytest · GitHub Actions

## Running the tests

Tests use a real PostgreSQL database (`tickets_test`, created automatically by the postgres container).

```bash
docker compose up -d postgres redis minio
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
pytest --cov=app --cov-report=term-missing
```

CI (GitHub Actions) runs migrations up/down on an empty database, the full test suite with coverage,
validates the compose file and builds the image on every pull request.

## Repository layout

```
app/
  core/        config, security (bcrypt, JWT), shared dependencies (auth, RBAC)
  db/          SQLAlchemy base, session, model registry
  modules/
    auth/      users, roles, /auth, /admin/users          (Aldiyar)
    orders/    venues, events, seats, reservations, orders (Zhalaladin)
    tickets/   tickets, notifications, audit log, stats    (Aiday)
  seed.py      idempotent seed data
alembic/       database migrations
infra/         nginx config, postgres init script
tests/         unit + integration tests
docs/          requirements, CAP/PACELC, diagrams, benchmarks
```

## Documentation

- [CONTRACT.md](CONTRACT.md) — tables, endpoints, concurrency & idempotency design
- [docs/](docs/) — requirements, HLD / LLD / ERD diagrams, CAP/PACELC rationale, benchmark results
- [AI_USAGE.md](AI_USAGE.md) — AI-use statement
