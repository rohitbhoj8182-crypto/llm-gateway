// Checks that the rate limit holds across all replicas (the state lives in Redis).
// One key with RPM requests/minute is hit at RPS requests/second for DURATION_S seconds
// through the load balancer. Expected admitted requests: the initial burst (RPM) plus
// the refill (RPM/60 per second). Run: docker compose run --rm k6 run /scripts/ratelimit.js
import http from 'k6/http';
import { Counter } from 'k6/metrics';

const BASE = __ENV.BASE_URL || 'http://localhost:8000';
const ADMIN = __ENV.ADMIN_TOKEN || 'dev-admin-token';
const RPM = parseInt(__ENV.RPM || '600');
const RPS = parseInt(__ENV.RPS || '50');
const DURATION_S = parseInt(__ENV.DURATION_S || '60');

const admitted = new Counter('admitted');
const limited = new Counter('limited');
const other = new Counter('other_status');

export const options = {
  scenarios: {
    flood: {
      executor: 'constant-arrival-rate',
      rate: RPS, timeUnit: '1s', duration: `${DURATION_S}s`,
      preAllocatedVUs: 50, maxVUs: 200,
    },
  },
  thresholds: { other_status: ['count==0'] },
};

export function setup() {
  const res = http.post(`${BASE}/admin/keys`, JSON.stringify({ name: 'k6-ratelimit', rpm_limit: RPM }),
    { headers: { Authorization: `Bearer ${ADMIN}`, 'Content-Type': 'application/json' } });
  return { key: res.json('key') };
}

export default function (data) {
  const res = http.post(`${BASE}/v1/chat/completions`,
    JSON.stringify({ model: 'mock', messages: [{ role: 'user', content: 'hi' }] }),
    { headers: { Authorization: `Bearer ${data.key}`, 'Content-Type': 'application/json' },
      responseCallback: http.expectedStatuses(200, 429) });
  if (res.status === 200) admitted.add(1);
  else if (res.status === 429) limited.add(1);
  else other.add(1);
}

export function handleSummary(data) {
  const got = data.metrics.admitted ? data.metrics.admitted.values.count : 0;
  const expected = Math.min(RPS * DURATION_S, RPM + Math.floor((RPM / 60) * DURATION_S));
  const msg = `\nadmitted=${got} expected≈${expected} (burst ${RPM} + refill ${RPM / 60}/s × ${DURATION_S}s)\n`;
  return { stdout: msg };
}
