// "Sales opening" load test (CONTRACT.md 4.5, owner: Aiday). Run it with loadtest/run.ps1.
//
// setup():   the seeded organizer creates a fresh published event with SEATS seats (one section),
//            and VUS buyers are registered and logged in (not measured as load).
// default(): every virtual user = one buyer, starting at the same moment. A buyer loads the seat map,
//            picks a random available seat, reserves it (Idempotency-Key) and pays. Seat taken (409)
//            -> tries another seat, up to 5 attempts. No seats left -> gives up.
// With 200 buyers and 100 seats, exactly 100 orders must succeed and the rest must get 409 / sold out.
// The "no double sale" proof (sold seats == paid orders) is a SQL check in run.ps1 after the run.

import http from 'k6/http';
import exec from 'k6/execution';
import { Counter } from 'k6/metrics';

const BASE = __ENV.BASE_URL || 'http://nginx';
const VUS = parseInt(__ENV.VUS || '200', 10);
const SEATS = parseInt(__ENV.SEATS || '100', 10); // must be a multiple of 25 (rows of 25 seats)
const MAX_ATTEMPTS = 5;

// 409 "seat taken" is an expected business answer under contention, not an error.
http.setResponseCallback(http.expectedStatuses(200, 201, 409));

const ordersPaid = new Counter('orders_paid');
const seatConflicts = new Counter('seat_conflicts_409');
const buyersSoldOut = new Counter('buyers_found_no_seat');
const unexpected = new Counter('unexpected_responses');

export const options = {
  setupTimeout: '20m', // 200 registrations = 400 bcrypt operations
  scenarios: {
    sales_opening: { executor: 'per-vu-iterations', vus: VUS, iterations: 1, maxDuration: '10m' },
  },
  summaryTrendStats: ['avg', 'med', 'p(90)', 'p(95)', 'max'],
  // k6 counts setup() requests (registrations) in the global metrics too. These always-true thresholds
  // only make k6 print the sub-metrics of the purchase scenario itself, which are the real results.
  thresholds: {
    'http_reqs{scenario:sales_opening}': ['count>=0'],
    'http_req_failed{scenario:sales_opening}': ['rate>=0'],
    'http_req_duration{scenario:sales_opening}': ['p(95)>=0'],
    'http_req_duration{name:get_seats}': ['p(95)>=0'],
    'http_req_duration{name:post_reservations}': ['p(95)>=0'],
    'http_req_duration{name:post_orders}': ['p(95)>=0'],
  },
};

const JSON_HEADERS = { 'Content-Type': 'application/json' };

function must(res, status, what) {
  if (res.status !== status) {
    throw new Error(`${what}: expected ${status}, got ${res.status} ${res.body}`);
  }
  return res.json();
}

export function setup() {
  const org = must(http.post(`${BASE}/api/v1/auth/login`,
    JSON.stringify({ email: 'organizer@tickets.kz', password: 'OrganizerPass123!' }),
    { headers: JSON_HEADERS }), 200, 'organizer login');
  const orgHeaders = Object.assign({}, JSON_HEADERS, { Authorization: `Bearer ${org.access_token}` });

  const stamp = Date.now();
  const venue = must(http.post(`${BASE}/api/v1/venues`,
    JSON.stringify({ name: `Load Test Arena ${stamp}`, city: 'Almaty', address: 'Abay 1' }),
    { headers: orgHeaders }), 201, 'create venue');
  const startsAt = new Date(Date.now() + 20 * 24 * 3600 * 1000).toISOString();
  const event = must(http.post(`${BASE}/api/v1/events`, JSON.stringify({
    venue_id: venue.id, title: `Sales opening ${stamp}`, category: 'concert', starts_at: startsAt,
    sections: [{ name: 'A', rows: SEATS / 25, seats_per_row: 25, price_kzt: 10000 }],
  }), { headers: orgHeaders }), 201, 'create event');
  must(http.patch(`${BASE}/api/v1/events/${event.id}/status`, JSON.stringify({ status: 'published' }),
    { headers: orgHeaders }), 200, 'publish event');

  // Register + log in all buyers, 20 at a time (http.batch sends them in parallel).
  const tokens = [];
  for (let start = 0; start < VUS; start += 20) {
    const ids = [];
    for (let i = start; i < Math.min(start + 20, VUS); i++) ids.push(i);
    const creds = ids.map((i) => ({ email: `load${stamp}_${i}@test.kz`, password: 'Passw0rd123' }));
    http.batch(creds.map((c) => ['POST', `${BASE}/api/v1/auth/register`,
      JSON.stringify(Object.assign({}, c, { full_name: 'Load Buyer', role: 'buyer' })), { headers: JSON_HEADERS }]))
      .forEach((r) => { if (r.status !== 201) throw new Error(`register: ${r.status} ${r.body}`); });
    http.batch(creds.map((c) => ['POST', `${BASE}/api/v1/auth/login`, JSON.stringify(c), { headers: JSON_HEADERS }]))
      .forEach((r) => tokens.push(must(r, 200, 'buyer login').access_token));
  }
  console.log(`EVENT_ID=${event.id}`);
  return { eventId: event.id, tokens };
}

export default function (data) {
  const vu = exec.vu.idInTest; // 1..VUS
  const headers = Object.assign({}, JSON_HEADERS, { Authorization: `Bearer ${data.tokens[vu - 1]}` });

  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    const map = http.get(`${BASE}/api/v1/events/${data.eventId}/seats?status=available`,
      { tags: { name: 'get_seats' } });
    if (map.status !== 200) { unexpected.add(1); return; }
    const seats = map.json();
    if (seats.length === 0) { buyersSoldOut.add(1); return; }
    const seat = seats[Math.floor(Math.random() * seats.length)];

    const res = http.post(`${BASE}/api/v1/reservations`, JSON.stringify({ seat_id: seat.id }),
      { headers: Object.assign({}, headers, { 'Idempotency-Key': `load-${vu}-${attempt}-res` }), tags: { name: 'post_reservations' } });
    if (res.status === 409) { seatConflicts.add(1); continue; }
    if (res.status !== 201) { unexpected.add(1); return; }

    const order = http.post(`${BASE}/api/v1/orders`, JSON.stringify({ reservation_id: res.json().id }),
      { headers: Object.assign({}, headers, { 'Idempotency-Key': `load-${vu}-${attempt}-order` }), tags: { name: 'post_orders' } });
    if (order.status === 201) { ordersPaid.add(1); } else { unexpected.add(1); }
    return;
  }
  buyersSoldOut.add(1); // 5 attempts, every seat it picked was taken
}
