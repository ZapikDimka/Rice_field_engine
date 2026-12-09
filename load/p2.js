// P2: змішаний відкритий потік на стенді integrated — 60% подань, 30% читань рейтингу, 10% каталогу.
// P2_MIX=mixed — подання рівномірно по завданнях; P2_MIX=hot — 90% подань в одне завдання.
// P2_TARGETS — один або два вузли API (http://api-a:8000,http://api-b:8000), запити розподіляються по черзі.
// Тип операції визначає номер ітерації (детерміновано), тож склад однаковий для всіх повторів.
import http from 'k6/http';
import exec from 'k6/execution';
import { Counter, Trend } from 'k6/metrics';

const rate = Number(__ENV.P2_RATE);
const seconds = Number(__ENV.P2_SECONDS);
const targets = __ENV.P2_TARGETS.split(',');
const hot = __ENV.P2_MIX === 'hot';
const prefix = __ENV.P2_PREFIX;
const correctEvery = Number(__ENV.P2_CORRECT_EVERY || 5);   // ≈ кожне 5-те нове подання — правильний прапор
const retryEvery = Number(__ENV.P2_RETRY_EVERY || 20);      // ≈ кожне 20-те — контрольний повтор попереднього ключа
const sessions = JSON.parse(open(__ENV.P2_SESSIONS)).sessions;
const data = JSON.parse(open(__ENV.P2_DATA));
const event = encodeURIComponent(data.event);

const started = new Counter('p2_started');
const submits = new Counter('p2_submit_started');
const receipts = new Counter('p2_receipts');
const retryOk = new Counter('p2_retry_ok');
const retryBad = new Counter('p2_retry_mismatch');
const boardOk = new Counter('p2_board_ok');
const catalogOk = new Counter('p2_catalog_ok');
const net = new Counter('p2_network_errors');
const server = new Counter('p2_5xx');
const other = new Counter('p2_other_http');
const nodeA = new Counter('p2_node_A');
const nodeB = new Counter('p2_node_B');
const receiptMs = new Trend('p2_receipt_ms', true);
const retryMs = new Trend('p2_retry_ms', true);
const boardMs = new Trend('p2_board_ms', true);
const catalogMs = new Trend('p2_catalog_ms', true);

export const options = {
    discardResponseBodies: true,
    systemTags: ['scenario', 'status', 'method', 'name'],
    summaryTrendStats: ['med', 'p(95)', 'max', 'count'],
    scenarios: { p2: {
        executor: 'constant-arrival-rate', rate, timeUnit: '1s', duration: `${seconds}s`,
        preAllocatedVUs: Math.max(8, Math.ceil(rate * 0.5)), maxVUs: Math.max(32, rate * 2),
        gracefulStop: '15s',
    } },
};

let last = null;  // остання прийнята спроба цього VU: для контрольного повтору з тим самим ключем

function classify(r) {
    if (r.status === 0) net.add(1);
    else if (r.status >= 500) server.add(1);
    else other.add(1);
}

function node(r) {
    const id = r.headers['X-Ingress-Id'];
    if (id === 'A') nodeA.add(1);
    else if (id === 'B') nodeB.add(1);
}

function headers(s, extra) {
    return Object.assign({ Cookie: `competition_session=${s.token}`, 'X-CSRF-Token': s.csrf }, extra || {});
}

function post(base, attempt) {
    return http.post(`${base}/tasks/${encodeURIComponent(attempt.task)}/submissions`,
        JSON.stringify({ answer: attempt.answer }), {
            headers: headers(attempt.session, { 'Content-Type': 'application/json', 'Idempotency-Key': attempt.key }),
            responseType: 'text', timeout: '10s', redirects: 0, tags: { name: 'submit' },
        });
}

function submit(base, i, slot) {
    const j = Math.floor(i / 10) * 6 + slot;  // порядковий номер подання у вікні
    // Детермінований хеш розв'язує учасника, правильність і повтор від номера завдання (j % K).
    const h = Math.imul((j + 1) ^ 0x9e3779b9, 0x85ebca6b) >>> 0;
    submits.add(1);
    if (last !== null && h % retryEvery === 0) {
        const r = post(base, last);
        node(r);
        if (r.status === 200) {
            retryMs.add(r.timings.duration);
            if (r.json('id') === last.id) retryOk.add(1); else retryBad.add(1);
        } else if (r.status === 202) retryBad.add(1);  // нова квитанція на вже прийнятий ключ — дубль
        else classify(r);
        return;
    }
    const k = hot ? (j % 10 < 9 ? 0 : 1 + (j % (data.tasks.length - 1))) : j % data.tasks.length;
    const attempt = {
        key: `${prefix}-${i}`, task: data.tasks[k], session: sessions[(h >>> 4) % sessions.length],
        answer: (h >>> 12) % correctEvery === 0 ? data.flags[k] : `wrong-${j}`,
    };
    const r = post(base, attempt);
    node(r);
    if (r.status === 202) {
        receiptMs.add(r.timings.duration);
        receipts.add(1);
        attempt.id = r.json('id');
        last = attempt;
    } else classify(r);
}

function read(base, i, path, name, okCounter, trend) {
    const s = sessions[i % sessions.length];
    const r = http.get(`${base}${path}`, { headers: headers(s), timeout: '10s', redirects: 0, tags: { name } });
    node(r);
    if (r.status === 200) { okCounter.add(1); trend.add(r.timings.duration); } else classify(r);
}

export default function () {
    const i = exec.scenario.iterationInTest;
    if (i === 0) console.log(`P2_FIRST=${Date.now()}`);
    started.add(1);
    const base = targets[(i + Math.floor(i / 10)) % targets.length];  // зсув, щоб кожен тип ішов на обидва вузли
    const slot = i % 10;
    if (slot < 6) submit(base, i, slot);
    else if (slot < 9) read(base, i, `/events/${event}/leaderboard`, 'leaderboard', boardOk, boardMs);
    else read(base, i, `/events/${event}/tasks`, 'catalog', catalogOk, catalogMs);
}

export function handleSummary(summary) {
    return { stdout: `P2_SUMMARY=${JSON.stringify(summary.metrics)}\n` };
}
