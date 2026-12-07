# Benchmarks and fault injection results

Owner: Aiday. Every number below is copied from real command output. The raw files are in
[docs/evidence/](evidence/); nothing was edited or invented (CONTRACT.md rule 10).

## Where and how it was measured

| | |
|---|---|
| Machine | Aldiyar's computer: AMD Ryzen 5 7500F (6 cores / 12 threads), 16 GB RAM (as reported by Aldiyar) |
| Docker | Docker 29.9.3, 12 CPUs and 7.6 GiB (8 123 068 416 bytes) for Docker ([docker_info.txt](evidence/docker_info.txt)) |
| Stack | normal configuration from `docker-compose.yml`: nginx, **3 api replicas × 2 uvicorn workers**, **2 workers**, PostgreSQL 16, Redis 7, MinIO ([compose_ps_output.txt](evidence/compose_ps_output.txt): all healthy) |
| Code | branch `feature/tickets-fault-tolerance` + the nginx and connection-pool fixes from PR #8 (`fix/nginx-503-retry`), see "Bugs found" below |
| Date | 2026-12-07 |

Why not on Aiday's laptop: it has 4 logical CPUs (Intel i3-1115G4) and could not keep 3 api replicas
healthy at the same time, so the numbers would describe the laptop, not the system.

Reproduce (Windows PowerShell, from the repository root):

```powershell
docker compose down -v
docker compose up --build -d --wait
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\fault_injection.ps1
docker compose up -d --wait
powershell -NoProfile -ExecutionPolicy Bypass -File loadtest\run.ps1
```

(Aldiyar ran it in a separate checkout whose compose project is called `verifyfix`, which is why the
container names in the raw files start with `verifyfix-` and k6 used the network `verifyfix_backend`.)

---

## 1. Bugs the scripts found (before PR #8)

The first runs on Aldiyar's computer failed. Numbers as reported by Aldiyar; **the raw output of these
failing runs was not saved**, so they are not in docs/evidence/.

| Test | Before the fix | Cause | Fix (PR #8) |
|---|---|---|---|
| Fault injection, step 3 (after step 2 restarted PostgreSQL) | step failed with **502** from nginx | During the PostgreSQL restart every api replica answered `/health` 503. nginx had `proxy_next_upstream ... http_503` and `max_fails=1`, so every 503 counted as a replica failure: **all 3 replicas were marked dead for 10 s**, and nginx answered 502 "no live upstreams" even after PostgreSQL was back. | `http_503` removed from `proxy_next_upstream`: a 503 from the app means "the shared database is down", another replica cannot help, so it must not mark the replica as dead. |
| Load test, 200 buyers / 100 seats | **81 × HTTP 500**, only **86 of 100** seats sold | PostgreSQL refused connections: "too many clients". Each process had a pool of 10 + 10 overflow: 8 processes (3 × 2 api + 2 workers) × 20 = 160 possible connections > PostgreSQL `max_connections = 100`. | Pool 5 + 5 per process (`db_pool_size`, `db_max_overflow` in settings): at most 8 × 10 = 80 connections. When the pool is full, a request waits for a free connection instead of failing. |

This is the point of fault injection and load testing: both bugs were invisible in unit/integration
tests (one process, one database connection at a time) and only appeared with 3 replicas under failure
or load.

---

## 2. Fault injection (after PR #8)

`scripts/fault_injection.ps1` sends `GET /health` through nginx every 200 ms in the background for the
whole run, and breaks one thing per step. Raw output: [fault_injection_output.txt](evidence/fault_injection_output.txt).

**Result: all 4 steps PASS.**

| Step | What the script did | Result |
|---|---|---|
| 1. api replica down | `docker stop` one of 3 api replicas for ~20 s | **93 requests while stopped, 0 failed**; replica healthy again 6.6 s after `docker start` |
| 2. PostgreSQL restart | `docker compose restart postgres` | `/health` answered 200 on the first probe after the restart command returned (0 s); first successful write (register a user) 0.5 s later |
| 3. worker killed | `docker kill` one of 2 workers, then a new purchase | the order got its ticket **1.1 s** after payment while the killed worker was `exited`; the ticket was issued by the surviving worker (its log: `issued=1 voided=0`) |
| 4. Redis down | `docker compose stop redis`, then `GET /admin/stats` as admin | answered with `cached=False` and 2 events (computed from PostgreSQL); Redis healthy again 6.3 s after start |

Background traffic per phase (from the same run):

| Phase | Seconds | Requests | 200 OK | Status codes | Replicas that answered |
|---|---|---|---|---|---|
| baseline | 10 | 47 | 47 | 200 × 47 | 3 |
| 1. api replica stopped | 21 | 93 | 93 | 200 × 93 | 3 |
| 2. postgres restart | 4.2 | 2 | 0 | 503 × 2 | 0 |
| 3. worker killed | 2.3 | 9 | 9 | 200 × 9 | 3 |
| 4. redis stopped | 4.8 | 22 | 22 | 200 × 22 | 3 |

How to read it:
- **Step 1:** losing a replica costs nothing visible: nginx retries on another replica. "3 replicas" in that
  phase is because the phase starts just before `docker stop`, so the stopping replica still answered
  the first requests.
- **Step 2:** while PostgreSQL restarts the API **refuses** (503) instead of answering without the
  database: this is the CP choice from [cap-pacelc.md](cap-pacelc.md). The background loop only
  managed 2 requests in this phase (both 503), because requests wait while the database is down.
  Limitation: the script does not measure how long `docker compose restart` itself took, so the exact
  total downtime is not in this output.
- **Steps 3 and 4:** a dead worker or a dead cache does not affect users at all.

---

## 3. Load test "sales opening" (after PR #8)

`loadtest/sales_opening.js` (k6 0.49.0 in Docker, through nginx): **200 buyers start at the same moment
and compete for 100 seats of one event.** Each buyer loads the seat map, picks a random free seat,
reserves it and pays; on 409 (seat taken) it tries another seat, up to 5 times.
Then `loadtest/run.ps1` checks the database with SQL.
Raw output: [run 1](evidence/loadtest_run1_vus200_seats100.txt), [run 2](evidence/loadtest_run2_vus200_seats100.txt).

### Correctness (the most important part)

| | Run 1 | Run 2 |
|---|---|---|
| Seats sold | **100 / 100** | **100 / 100** |
| Paid orders | **100** | **100** |
| Seats with more than one paid order (**double sale**) | **0** | **0** |
| Seats left reserved but unpaid | 0 | 0 |
| Tickets issued by the workers | 100 (all present 7.1 s after the test ended) | 100 (all present 7.1 s after the test ended) |
| Buyers who paid / found no seat | 100 / 100 | 100 / 100 |
| 409 "seat taken" answers (expected under contention) | 218 | 217 |

**Sold seats == paid orders and 0 double sales in both runs**: row locks (`SELECT ... FOR UPDATE`) and the
partial UNIQUE indexes hold under 200 parallel buyers on 3 replicas.

### Performance

Only the purchase scenario (`{scenario:sales_opening}`), without the setup requests that registered the
200 buyers:

| | Run 1 | Run 2 |
|---|---|---|
| Requests (seat map + reservation + order) | 836 | 834 |
| **Error rate** (anything except 200 / 201 / 409) | **0.00 %** (0 of 836) | **0.00 %** (0 of 834) |
| Latency avg / median | 213.02 ms / 211 ms | 200.17 ms / 202.66 ms |
| **Latency p95** | **377.24 ms** | **370.94 ms** |
| Latency max | 729.41 ms | 645.91 ms |
| p95 `GET /events/{id}/seats` | 317.58 ms | 319.44 ms |
| p95 `POST /reservations` | 414.67 ms | 393.96 ms |
| p95 `POST /orders` | 442.41 ms | 439.08 ms |
| Duration of the purchase scenario (k6 timer) | 1.1 s | 1.1 s |
| **Throughput** | **≈ 760 req/s** (836 / 1.1 s) | **≈ 760 req/s** (834 / 1.1 s) |

About throughput: k6 prints `http_reqs{scenario:sales_opening} ... 51.1/s`, but that divides by the
whole run (16.4 s), which includes about 15 s of `setup()` (400 bcrypt registrations/logins).
The purchase scenario itself ran 1.1 s (k6's progress line `00m01.1s`), so 836 / 1.1 s ≈ 760 req/s.
The timer is rounded to 0.1 s, so the true value is roughly between 730 and 800 req/s.
(Cross-check: all requests 1240 − scenario 836 = 404 = 200 registrations + 200 logins + 4 organizer
requests in setup.)

The writes (`POST /reservations`, `POST /orders`) are the slowest: they wait on row locks of the same
seats and on free database connections, which is exactly the PC/EC trade-off (consistency over latency).

### Eventual consistency of tickets under a burst

| | Run 1 | Run 2 |
|---|---|---|
| Payment → worker picked the order (`issued_at − orders.created_at`), avg | 5.76 s | 4.59 s |
| same, max | 9.92 s | 8.71 s |

A single order gets its ticket in about 1-3 s (fault injection step 3: 1.1 s). Here 100 orders arrived
within about one second, and the 2 workers take at most 10 orders per pass every 2 s each, so the last
tickets waited up to ~10 s. The purchase itself was not slowed down by this: issuing is asynchronous
(EL in PACELC). More worker replicas or a bigger batch would shorten the queue.

---

## Limitations

- One machine: k6, nginx, 3 api replicas, workers and PostgreSQL share the same 12 CPUs, so the load
  generator competes with the system it measures.
- Two load runs and one fault-injection run; numbers will vary between runs and machines.
- The "before PR #8" numbers are reported, not backed by saved output.
