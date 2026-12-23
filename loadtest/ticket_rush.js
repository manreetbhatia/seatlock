// 2,000 users rush for 50 seats. Every winner also sends their payment twice at
// the same moment, like a phone retrying on bad Wi-Fi.
import crypto from 'k6/crypto';
import encoding from 'k6/encoding';
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Counter, Trend } from 'k6/metrics';

const BASE = __ENV.BASE_URL || 'http://localhost:8000';
const USERS = Number(__ENV.USERS || 2000);
const SEATS = Number(__ENV.SEATS || 50);
const SPREAD_S = Number(__ENV.SPREAD_S || 5); // users arrive over this many seconds; 0 = all at once

// Logging in 2,000 users would measure password hashing, not booking. So the test
// signs its own login tokens with the development secret.
const SECRET = __ENV.JWT_SECRET || 'development-only-secret-do-not-deploy';
function login(user, role = 'user') {
  const part = (value) => encoding.b64encode(JSON.stringify(value), 'rawurl');
  const body = `${part({ alg: 'HS256', typ: 'JWT' })}.${part({ sub: user, role, exp: Math.floor(Date.now() / 1000) + 3600 })}`;
  return { 'Content-Type': 'application/json', Authorization: `Bearer ${body}.${crypto.hmac('sha256', SECRET, body, 'base64rawurl')}` };
}

const booked = new Counter('tickets_booked');
const soldOut = new Counter('sold_out_responses');
const unexpected = new Counter('unexpected_responses');
const holdTime = new Trend('hold_duration', true);

http.setResponseCallback(http.expectedStatuses(200, 201, 409));

export const options = {
  scenarios: {
    rush: { executor: 'per-vu-iterations', vus: USERS, iterations: 1, maxDuration: '2m' },
  },
  thresholds: {
    tickets_booked: [`count==${Math.min(SEATS, USERS)}`],
    ...(USERS > SEATS ? { sold_out_responses: [`count==${USERS - SEATS}`] } : {}),
    unexpected_responses: ['count==0'],
    checks: ['rate==1'],
  },
  summaryTrendStats: ['med', 'p(95)', 'p(99)', 'max'],
};

export function setup() {
  const res = http.post(`${BASE}/events`, JSON.stringify({ name: 'Load test', seats: SEATS }), {
    headers: login('load-test-admin', 'admin'),
  });
  if (res.status !== 201) throw new Error(`Could not create event: ${res.status} ${res.body}`);
  return { eventId: res.json('event_id') };
}

export default function ({ eventId }) {
  sleep(Math.random() * SPREAD_S);
  const headers = login(`load-${eventId}-${__VU}`);

  const hold = http.post(`${BASE}/events/${eventId}/holds`, '{}', { headers });
  holdTime.add(hold.timings.duration);
  if (hold.status === 409 && hold.json('error') === 'SOLD_OUT') return soldOut.add(1);
  if (hold.status !== 201) return unexpected.add(1);

  const payment = {
    method: 'POST',
    url: `${BASE}/orders`,
    body: JSON.stringify({ hold_id: hold.json('hold_id') }),
    params: { headers: { ...headers, 'Idempotency-Key': `order-${eventId}-${__VU}` } },
  };
  // The duplicate either replays the first answer or hears "still running".
  const replies = http.batch([payment, payment]);
  if (replies.some((r) => r.status === 201)) booked.add(1);
  else unexpected.add(1);
}

export function teardown({ eventId }) {
  const audit = http.get(`${BASE}/events/${eventId}/audit`).json();
  console.log(`Database audit: ${JSON.stringify(audit)}`);
  const expected = Math.min(SEATS, USERS);
  check(audit, {
    'every sold seat was sold once': (a) =>
      a.booked_seats === expected && a.confirmed_orders === expected && a.distinct_seats_sold === expected,
    'every buyer was charged once': (a) => a.captured_charges === expected,
  });
}
