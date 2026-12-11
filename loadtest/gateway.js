// Throughput and latency test against the mock route (no API spend).
//
//   docker compose run --rm k6                                   (inside the compose stack)
//   k6 run -e BASE_URL=https://your-host loadtest/gateway.js     (against a deployment)
//
// Env: BASE_URL, ADMIN_TOKEN, MODEL (default "mock"), CACHE_RATIO (share of
// repeatable temperature=0 requests, default 0.5), PEAK_RPS (default 300).
import http from 'k6/http';
import { check } from 'k6';
import { Rate } from 'k6/metrics';

const BASE = __ENV.BASE_URL || 'http://localhost:8000';
const ADMIN = __ENV.ADMIN_TOKEN || 'dev-admin-token';
const MODEL = __ENV.MODEL || 'mock';
const CACHE_RATIO = parseFloat(__ENV.CACHE_RATIO || '0.5');
const PEAK = parseInt(__ENV.PEAK_RPS || '300');

const cacheHitRate = new Rate('gateway_cache_hit_rate');
const failoverRate = new Rate('gateway_failover_rate');

export const options = {
  scenarios: {
    ramp: {
      executor: 'ramping-arrival-rate',
      startRate: 10,
      timeUnit: '1s',
      preAllocatedVUs: 100,
      maxVUs: 1000,
      stages: [
        { target: PEAK, duration: '30s' },
        { target: PEAK, duration: '2m' },
        { target: 0, duration: '15s' },
      ],
    },
  },
  thresholds: {
    http_req_failed: ['rate<0.01'],
    'http_req_duration{name:chat}': ['p(95)<300', 'p(99)<800'],
  },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'],
};

export function setup() {
  const res = http.post(
    `${BASE}/admin/keys`,
    JSON.stringify({ name: 'k6-load', rpm_limit: 1000000 }),
    { headers: { Authorization: `Bearer ${ADMIN}`, 'Content-Type': 'application/json' } },
  );
  if (res.status !== 201) throw new Error(`could not create key: ${res.status} ${res.body}`);
  return { key: res.json('key') };
}

export default function (data) {
  const repeatable = Math.random() < CACHE_RATIO;
  const content = repeatable
    ? `FAQ question #${Math.floor(Math.random() * 50)}`
    : `unique prompt ${__VU}-${__ITER}-${Math.random()}`;
  const body = {
    model: MODEL,
    messages: [{ role: 'user', content }],
    temperature: repeatable ? 0 : 0.7,
    max_tokens: 64,
  };
  const res = http.post(`${BASE}/v1/chat/completions`, JSON.stringify(body), {
    headers: { Authorization: `Bearer ${data.key}`, 'Content-Type': 'application/json' },
    tags: { name: 'chat' },
  });
  check(res, { 'status is 200': (r) => r.status === 200 });
  if (res.status === 200) {
    cacheHitRate.add(res.headers['X-Cache'] === 'HIT');
    failoverRate.add(res.headers['X-Gateway-Attempts'] !== undefined && res.headers['X-Gateway-Attempts'] !== '1');
  }
}
