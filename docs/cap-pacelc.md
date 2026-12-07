# CAP and PACELC choices

Owner: Aiday. Evidence (tests, fault injection, load test): [benchmarks.md](benchmarks.md).

## The two theorems in one paragraph each

**CAP.** When the network splits the system (a **P**artition), a component that cannot reach the data
must choose: answer anyway with possibly wrong / stale data (**A**vailability) or refuse to answer
(**C**onsistency). It cannot have both during the partition.

**PACELC** adds the normal case: if there is a **P**artition choose **A** or **C**, **E**lse (no failure)
choose low **L**atency or **C**onsistency. Even with a healthy network, strong consistency costs time
(locks, waiting, synchronous work), so every path makes a latency/consistency choice too.

## Our architecture in these terms

- **PostgreSQL is a single primary** and the only source of truth. There are no replicas to disagree,
  so "partition" for us means: an api replica or a worker **cannot reach PostgreSQL** (or Redis / MinIO).
- **api replicas are stateless** (JWT, no sessions), so losing one is not a consistency question at all:
  nginx sends the request to another replica.
- **Redis** is only a cache and **MinIO** only stores PDFs: neither is a source of truth.

## Choice per path

| Path | PACELC | What happens on a partition (P) | What happens normally (E) | Why this choice |
|---|---|---|---|---|
| Reserve / buy a seat (`POST /reservations`, `POST /orders`) | **PC / EC** | api cannot reach PostgreSQL -> the request fails (5xx) and `/health` returns 503. No seat is sold "offline". | `SELECT ... FOR UPDATE` on the seat row: buyers of the same seat **wait** for each other; partial UNIQUE indexes as a second line of defence. Slower under contention, but a seat is sold exactly once. | Selling one seat twice is far worse than asking a buyer to retry. Idempotency-Key makes the retry safe. |
| Check a ticket at the door (`POST /tickets/verify`) | **PC / EC** | Refused if the DB is unreachable. | `SELECT ... FOR UPDATE` on the ticket row: two parallel scans -> exactly one 200, the other 409. | Letting two people in on one ticket is the same kind of error as a double sale. |
| Issue the ticket PDF (worker) | **PA / EL** (for the purchase) | Payment does not depend on MinIO or the worker: if MinIO is down the order is still paid, the worker logs the error and retries every 2 s. | The buyer gets `201 paid` immediately; the ticket appears about 1-3 s later, up to ~10 s during a sales-opening burst (**eventual consistency**). | A fast, available checkout matters more than having the PDF in the same second. `FOR UPDATE SKIP LOCKED` lets 2 workers share the work; UNIQUE `tickets.order_id` keeps "one ticket per order" true even after a crash. |
| Admin stats (`GET /admin/stats`) | **PA / EL** | Redis down -> stats are computed directly from PostgreSQL (`"cached": false`), still 200. | Served from Redis for 30 s (`"cached": true`): fast, but up to 30 s old. | Admins look at trends, not at the exact last sale; a short stale window is acceptable. |
| Seat map / event list (`GET /events...`) | **PC / EL-ish** | Fails if PostgreSQL is unreachable (no cache in front). | Read from the primary with no locks: fast, and may be out of date a moment later. The real check happens under the lock when buying. | A seat shown as "available" can be gone 1 s later; the reservation answers 409 and the buyer picks another seat. |

## What we deliberately gave up

- **No availability for purchases during a database outage.** With a single primary, a PostgreSQL
  restart means refused requests (503) until it is back (see fault injection step 2 in [benchmarks.md](benchmarks.md)). A standby
  replica with automatic failover would shorten this, but adds the classic risk of two primaries
  (split brain), so for this project we kept one primary.
- **Fresh admin numbers.** Up to 30 s stale, by design (test `test_admin_stats_cache_miss_hit_and_staleness`).
- **Instant tickets.** The ticket is eventually consistent with the order: about 1-3 s after payment
  for a single order, and up to ~10 s when 100 orders arrive within one second (both measured in
  [benchmarks.md](benchmarks.md)); a refunded ticket is voided within the next worker loop,
  and until then `verify` already rejects it by checking the order status.

## Where each claim is proven

| Claim | Proof |
|---|---|
| One seat is sold once under contention | `tests/test_orders.py::test_50_buyers_same_seat_exactly_one_wins`; load test "sold seats == paid orders, 0 double sales" in [benchmarks.md](benchmarks.md) |
| One ticket lets in one person | `tests/test_tickets.py::test_parallel_verify_of_one_code_exactly_one_200` |
| Two workers never issue two tickets for one order | `tests/test_tickets.py::test_two_workers_in_parallel_issue_each_ticket_exactly_once` |
| Losing an api replica / a worker / Redis does not stop the service; PostgreSQL restart is short | `scripts/fault_injection.ps1`, results in [benchmarks.md](benchmarks.md) |
