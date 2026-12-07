import http from 'k6/http';
import { check } from 'k6';
import { Counter } from 'k6/metrics';

const BASE_URL = __ENV.BASE_URL || 'http://localhost:8080';
const TARGET_RPS = parseInt(__ENV.TARGET_RPS || '50', 10);
const DURATION = __ENV.DURATION || '30s';

const businessResponses = new Counter('business_responses_total');

export const options = {
  scenarios: {
    p2_finish_spike: {
      executor: 'constant-arrival-rate',
      rate: TARGET_RPS,
      timeUnit: '1s',
      duration: DURATION,
      preAllocatedVUs: 32,
      maxVUs: 128,
    },
  },
  thresholds: {
    http_req_duration: ['p(95)<500'],
    'http_req_failed{expected_response:true}': ['rate<0.01'],
  },
};

const USERS = ['U1', 'U2', 'U3', 'U4'];

export default function () {
  const user = USERS[__VU % USERS.length];
  const roll = Math.random();

  if (roll < 0.70) {
    // 70% — подання відповідей (частина з повтором Idempotency-Key)
    const isRetry = Math.random() < 0.15;
    const seq = isRetry ? Math.max(0, __ITER - 1) : __ITER;
    const idemKey = `k6-${user}-vu${__VU}-iter${seq}`;
    const isCorrectFlag = (__ITER % 5 === 0);
    const answer = isCorrectFlag ? 'CTF{reverse_alpha_1}' : `CTF{wrong_${__ITER}}`;

    const res = http.post(
      `${BASE_URL}/tasks/T1/submissions`,
      JSON.stringify({ answer: answer }),
      {
        headers: {
          'Content-Type': 'application/json',
          'X-User-Id': user,
          'Idempotency-Key': idemKey,
        },
        tags: { expected_response: 'true' },
      }
    );

    const ok = check(res, {
      'submit status is 202 or 200': (r) => r.status === 202 || r.status === 200,
      'receipt has id and received_at': (r) => {
        const body = r.json();
        return body && body.id && body.received_at;
      },
    });
    if (ok) businessResponses.add(1);
  } else {
    // 30% — оновлення історії моїх подань (імітація F5)
    const res = http.get(`${BASE_URL}/events/E1/submissions/me?task_id=T1`, {
      headers: { 'X-User-Id': user },
      tags: { expected_response: 'true' },
    });

    check(res, {
      'history status is 200': (r) => r.status === 200,
    });
  }
}