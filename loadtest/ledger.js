// k6 load test for the ledger API. Run with loadtest/run.sh, which creates a merchant and passes its key.
//
// Scenarios, one after the other (or only one: SCENARIO=steady):
//   steady      a fixed arrival rate of transfers between 20 accounts: latency at a known load
//   throughput  as many transfers as 50 clients can send, no pauses: the maximum rate
//   hot         20 clients moving money between the same 2 accounts: the cost of row-lock contention
//   retries     every transfer sent twice with the same Idempotency-Key: the second must be a replay
import http from 'k6/http';
import { check } from 'k6';

const BASE = __ENV.BASE_URL || 'http://api:8000';
const KEY = __ENV.API_KEY;
const RATE = Number(__ENV.RATE || 100);
const DURATION = __ENV.DURATION || '30s';
const ACCOUNTS = 20;

const SCENARIOS = {
    steady: { executor: 'constant-arrival-rate', exec: 'steady', rate: RATE, timeUnit: '1s', duration: DURATION,
              preAllocatedVUs: 50, maxVUs: 200 },
    throughput: { executor: 'constant-vus', exec: 'steady', vus: 50, duration: DURATION, startTime: '35s' },
    hot: { executor: 'constant-vus', exec: 'hot', vus: 20, duration: DURATION, startTime: '70s' },
    retries: { executor: 'constant-vus', exec: 'retries', vus: 10, duration: DURATION, startTime: '105s' },
};

export const options = {
  // SCENARIO=steady runs just that one, straight away (the crash test uses it).
  scenarios: __ENV.SCENARIO ? { [__ENV.SCENARIO]: { ...SCENARIOS[__ENV.SCENARIO], startTime: '0s' } } : SCENARIOS,
  // Listed so the summary reports each scenario on its own; the limits are loose on purpose.
  thresholds: {
    'http_req_duration{scenario:steady}': ['p(95)<2000'],
    'http_req_duration{scenario:throughput}': ['p(95)<5000'],
    'http_req_duration{scenario:hot}': ['p(95)<5000'],
    'http_req_duration{scenario:retries}': ['p(95)<5000'],
    'http_reqs{scenario:steady}': ['count>0'],
    'http_reqs{scenario:throughput}': ['count>0'],
    'http_reqs{scenario:hot}': ['count>0'],
    'http_reqs{scenario:retries}': ['count>0'],
    'checks{scenario:retries}': ['rate>0.99'],
    http_req_failed: ['rate<0.01'],
  },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'],
};

let counter = 0;
const newKey = () => `k6-${__VU}-${counter++}-${Math.random().toString(36).slice(2)}`;  // unique per request

function postJson(path, body, key) {
  return http.post(`${BASE}${path}`, JSON.stringify(body), { headers: {
    Authorization: `Bearer ${KEY}`, 'Content-Type': 'application/json', 'Idempotency-Key': key || newKey() } });
}

function openAccount(kind, allowNegative) {
  const response = postJson('/accounts', { currency: 'EGP', kind, allow_negative: allowNegative });
  if (response.status !== 201) throw new Error(`setup failed: ${response.status} ${response.body}`);
  return response.json('id');
}

export function setup() {
  const bank = openAccount('external', true);
  const accounts = Array.from({ length: ACCOUNTS }, () => openAccount('merchant', false));
  const hotPair = [openAccount('merchant', false), openAccount('merchant', false)];
  for (const id of [...accounts, ...hotPair]) {
    postJson('/transfers', { from_account_id: bank, to_account_id: id, amount: 100000000, currency: 'EGP' });
  }
  return { accounts, hotPair };
}

function transfer(from, to, key) {
  return postJson('/transfers', { from_account_id: from, to_account_id: to, amount: 1 + Math.floor(Math.random() * 100),
                                  currency: 'EGP' }, key);
}

function twoOf(ids) {
  const from = ids[Math.floor(Math.random() * ids.length)];
  let to = from;
  while (to === from) to = ids[Math.floor(Math.random() * ids.length)];
  return [from, to];
}

export function steady(data) {
  const [from, to] = twoOf(data.accounts);
  check(transfer(from, to), { 'transfer 201': (r) => r.status === 201 });
}

export function hot(data) {
  const [from, to] = twoOf(data.hotPair);
  check(transfer(from, to), { 'transfer 201': (r) => r.status === 201 });
}

export function retries(data) {
  const [from, to] = twoOf(data.accounts);
  const key = newKey();
  const body = { from_account_id: from, to_account_id: to, amount: 7, currency: 'EGP' };
  const first = postJson('/transfers', body, key);
  const again = postJson('/transfers', body, key);
  check(again, {
    'retry replayed': (r) => r.status === 201 && r.headers['Idempotent-Replayed'] === 'true',
    'same response': (r) => r.body === first.body,
  });
}

export function handleSummary(data) {
  return { '/results/summary.json': JSON.stringify(data, null, 1), stdout: textSummary(data) };
}

function textSummary(data) {
  const lines = [];
  for (const name of ['steady', 'throughput', 'hot', 'retries']) {
    const duration = data.metrics[`http_req_duration{scenario:${name}}`];
    const reqs = data.metrics[`http_reqs{scenario:${name}}`];
    if (!duration || !reqs || reqs.values.count === 0) continue;
    const v = duration.values;
    lines.push(`${name.padEnd(11)} requests ${String(reqs.values.count).padStart(7)}  ` +
               `p50 ${v['p(50)'].toFixed(1)} ms  p95 ${v['p(95)'].toFixed(1)} ms  p99 ${v['p(99)'].toFixed(1)} ms`);
  }
  lines.push(`failed requests: ${(data.metrics.http_req_failed.values.rate * 100).toFixed(2)}%`);
  return lines.join('\n') + '\n';
}
