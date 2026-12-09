// P2: один запит на заплановану операцію. Єдина ціль — gateway одноразової Compose-мережі.
import http from 'k6/http';
import exec from 'k6/execution';
import { sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

const { event_id: event, start_at: start, end_at: end, tasks, users } = JSON.parse(open('/tmp/contest.json'));
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
const board = `/events/${event}/leaderboard?page=1`;
const rate = Number(__ENV.MIX_RATE), seconds = Number(__ENV.MIX_SECONDS);
const planned = rate * seconds, nodes = Number(__ENV.P2_NODES), profile = __ENV.P2_CASE;
const seed = Number(__ENV.P2_SEED || '17');
if (!Number.isSafeInteger(rate) || rate < 1 || !Number.isSafeInteger(seconds) || seconds < 1 ||
    !Number.isSafeInteger(planned) || planned % 10 !== 0 || ![1, 2].includes(nodes) ||
    !['spread', 'hot'].includes(profile) || !Number.isInteger(seed) || seed < 0 || seed > 0xffffffff ||
    !uuid.test(event) || !Number.isFinite(Date.parse(start)) || !Number.isFinite(Date.parse(end)) ||
    tasks.length !== 8 || new Set(tasks.map((t) => t.task_id)).size !== tasks.length ||
    tasks.some((t) => !uuid.test(t.task_id) || !t.flag) || users.length < 2 ||
    users.some((u) => !u.token || !u.csrf || !u.entry_id) || new Set(users.map((u) => u.entry_id)).size !== users.length) {
    throw new Error('Некоректні параметри фінішного потоку або приватна P2-фікстура');
}

// Та сама послідовність для 1 і 2 API, незалежно від кількості VU та порядку завершення HTTP.
// Перестановки створюються з публічного seed, не із секретних прапорів чи випадкових ID бази.
function permutation(length, salt) {
    const indices = Array.from({ length }, (_, i) => i);
    let state = (seed ^ salt) >>> 0;
    for (let i = length - 1; i > 0; --i) {
        state = (Math.imul(1664525, state) + 1013904223) >>> 0;
        const j = Math.floor((state / 0x100000000) * (i + 1));
        [indices[i], indices[j]] = [indices[j], indices[i]];
    }
    return indices;
}
const taskOrder = permutation(tasks.length, 1), coldOrder = taskOrder.filter((i) => i !== 0);
const userOrder = permutation(users.length, 2);
function target(ordinal) {
    if (profile === 'spread') return taskOrder[ordinal % tasks.length];
    // Окремо для нових заявок і повторів: дев’ять із кожних десяти на завдання №0.
    return ordinal % 10 === 9 ? coldOrder[Math.floor(ordinal / 10) % coldOrder.length] : 0;
}
function participant(ordinal) {
    return users[userOrder[(ordinal + Math.floor(ordinal / users.length)) % users.length]];
}
function anchorUser(index) { return users[userOrder[index % users.length]]; }
const wrong = 'p2-incorrect'; // Не може збігтися з 32 шістнадцятковими символами еталона.
const mixSubmit = new Counter('mix_submit'), mixBoard = new Counter('mix_board'), mixCatalog = new Counter('mix_catalog');
const dispatches = tasks.map((_, i) => new Counter(`submit_task_${i}`));
const newTasks = tasks.map((_, i) => new Counter(`new_task_${i}`));
const created = new Counter('ack_created'), replayed = new Counter('ack_replayed'), verified = new Counter('replay_verified');
const receiptMs = new Trend('receipt_ms', true), technical = new Rate('tech_failures');
const network = new Counter('network_errors'), server = new Counter('http_5xx'), semantic = new Counter('semantic_errors');
const apiA = new Counter('api_a'), apiB = new Counter('api_b');
const maxVUs = Math.max(16, Math.min(128, rate * 2));
export const options = {
    discardResponseBodies: true, systemTags: ['scenario', 'method', 'name', 'status'],
    summaryTrendStats: ['min', 'med', 'p(95)', 'max', 'count'], setupTimeout: '180s',
    scenarios: { finish: { executor: 'constant-arrival-rate', timeUnit: '1s', rate, duration: `${seconds}s`,
        preAllocatedVUs: Math.min(maxVUs, Math.max(8, Math.ceil(rate / 2))), maxVUs, gracefulStop: '8s' } },
    thresholds: { dropped_iterations: ['count==0'], receipt_ms: ['p(95)<=500'], tech_failures: ['rate<0.01'],
        semantic_errors: ['count==0'], api_a: ['count>0'], api_b: [nodes === 2 ? 'count>0' : 'count==0'],
        mix_submit: [`count==${6 * (planned / 10)}`], mix_board: [`count==${3 * (planned / 10)}`],
        mix_catalog: [`count==${planned / 10}`], ack_created: [`count==${planned / 2}`],
        ack_replayed: [`count==${planned / 10}`], replay_verified: [`count==${planned / 10}`] },
};

function ensure(ok, reason) {
    if (!ok) semantic.add(1, { reason });
    return ok;
}
function call(method, path, name, user, measured, answer = null, key = null) {
    const headers = {};
    if (user) headers.Cookie = `competition_session=${user.token}; competition_csrf=${user.csrf}`;
    if (key !== null) {
        headers['X-CSRF-Token'] = user.csrf;
        headers['Content-Type'] = 'application/json';
        headers['Idempotency-Key'] = key;
    }
    const body = answer === null ? null : JSON.stringify({ answer });
    const sent = Date.now();
    const r = http.request(method, `http://gateway${path}`, body,
        { headers, tags: { name }, redirects: 0, responseType: 'text', timeout: '5s' });
    const ms = Date.now() - sent;
    const ioError = !r.status || Boolean(r.error_code && r.error_code < 1400);
    if (measured) {
        technical.add(ioError || r.status >= 500);
        if (ioError) network.add(1);
        if (r.status >= 500) server.add(1);
        if (!ioError && r.status < 500) {
            const node = r.headers['X-Ingress-Id'];
            if (node === 'A') apiA.add(1);
            else if (node === 'B') apiB.add(1); // Поріг для одного API перевіряє фактичний нуль, а не відфільтрований.
            else ensure(false, 'ingress');
        }
    }
    return ioError || r.status >= 500 ? null : { r, ms };
}
function json(result, statuses) {
    if (!result || !ensure(statuses.includes(result.r.status), 'http_status')) return null;
    try {
        const v = result.r.json();
        return ensure(v && typeof v === 'object' && !Array.isArray(v), 'json_object') ? v : null;
    } catch (_) { ensure(false, 'json_parse'); return null; }
}
function submit(index, user, key, answer, measured, anchor = null) {
    const result = call('POST', `/tasks/${tasks[index].task_id}/submissions`,
        measured ? (anchor ? 'replay' : 'submit') : 'setup_anchor', user, measured, answer, key);
    const v = json(result, [200, 202]);
    if (!v || !ensure(uuid.test(v.id), 'receipt_id')) return null;
    console.log(`ACK=${v.id}`); // Також для повторів і якорів: звірка не залежить від порогів k6.
    if (measured) {
        if (result.r.status === 202) { created.add(1); newTasks[index].add(1); }
        else replayed.add(1);
    }
    if (!ensure(v.status_url === `/submissions/${v.id}` && Number.isFinite(Date.parse(v.received_at)) &&
        (anchor ? result.r.status === 200 && v.id === anchor.id && v.received_at === anchor.received_at && v.status === 'incorrect'
            : result.r.status === 202 && v.status === 'pending'), 'receipt_contract')) return null;
    if (measured) { receiptMs.add(result.ms); if (anchor) verified.add(1); }
    return v;
}
function readBoard(measured) {
    const result = call('GET', board, measured ? 'leaderboard' : 'setup_board', null, measured);
    if (!measured && result && result.r.status === 404) return false; // До першого готового знімка.
    const v = json(result, [200]);
    return v && ensure(v.event_id === event && v.page === 1 && Number.isSafeInteger(v.version) && v.version > 0 &&
        v.final === false && Number.isFinite(Date.parse(v.built_at)) && v.total_entries === users.length &&
        v.page_size > 0 && Array.isArray(v.rows) && v.rows.length === Math.min(v.page_size, users.length) &&
        v.rows.every((row) => typeof row.entry_id === 'string' && Number.isInteger(row.rank) && row.rank > 0 &&
            Number.isInteger(row.points) && row.points >= 0), 'leaderboard_page');
}

export function setup() {
    for (const counter of [network, server, semantic, apiA, apiB, ...dispatches, ...newTasks]) counter.add(0);
    const wait = Date.parse(start) - Date.now();
    if (wait > 0) sleep(wait / 1000);
    const measureStart = Date.parse(end) - 1000 * (seconds + 3);
    while (!readBoard(false)) {
        if (Date.now() >= measureStart) throw new Error('Не готовий попередній знімок P2');
        sleep(0.15);
    }
    const anchors = tasks.map((_, i) => {
        const v = submit(i, anchorUser(i), `p2-anchor-${i}`, wrong, false);
        if (!v) throw new Error('Не отримано нову контрольну квитанцію P2');
        return v;
    });
    for (let i = 0; i < anchors.length; ++i) {
        const anchor = anchors[i], user = anchorUser(i);
        while (true) {
            const v = json(call('GET', anchor.status_url, 'setup_verdict', user, false), [200]);
            if (!v || v.id !== anchor.id || v.task_id !== tasks[i].task_id || v.entry_id !== user.entry_id ||
                v.received_at !== anchor.received_at) throw new Error('Не збігається контрольна квитанція P2');
            if (v.status === 'incorrect') break;
            if (v.status !== 'pending' || Date.now() >= measureStart) throw new Error('Не отримано контрольний вердикт incorrect');
            sleep(0.15);
        }
    }
    // Не зміщуємо потік за браком часу: порівнюємо однакове вікно аж до трьох секунд перед дедлайном.
    const left = measureStart - Date.now();
    if (left < 0) throw new Error('Підготовка не вклалася у задане вікно P2');
    sleep(left / 1000);
    return anchors;
}
export default function (anchors) {
    const i = exec.scenario.iterationInTest;
    if (i >= planned) return; // Права межа таймера k6 не належить вимірюваному інтервалу.
    if (i === 0) console.log(`FIRST=${exec.scenario.startTime}`);
    const block = Math.floor(i / 10), slot = i % 10;
    if (slot < 6) {
        const replay = slot === 5, ordinal = replay ? block : block * 5 + slot, index = target(ordinal);
        mixSubmit.add(1); dispatches[index].add(1);
        if (replay) submit(index, anchorUser(index), `p2-anchor-${index}`, wrong, true, anchors[index]);
        else {
            const good = ordinal % 3 !== 2;
            submit(index, participant(ordinal), `p2-${good ? 'good' : 'bad'}-${ordinal}`,
                good ? tasks[index].flag : wrong, true);
        }
    } else if (slot < 9) {
        mixBoard.add(1); readBoard(true);
    } else {
        mixCatalog.add(1);
        const task = tasks[taskOrder[block % tasks.length]].task_id;
        const v = json(call('GET', `/tasks/${task}`, 'catalog_detail', participant(block), true), [200]);
        if (v) ensure(v.card && v.card.event_id === event && v.card.task_id === task &&
            v.card.access_status === 'open' && v.card.unlock_rule === 'at_start' &&
            typeof v.statement === 'string' && Array.isArray(v.attachments), 'task_card');
    }
}
export function handleSummary(summary) { return { stdout: `SUMMARY=${JSON.stringify(summary.metrics)}\n` }; }
