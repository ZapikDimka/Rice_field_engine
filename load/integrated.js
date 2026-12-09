import http from 'k6/http';
import exec from 'k6/execution';
import crypto from 'k6/crypto';
import { sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

// Лише одноразовий локальний стенд. Зовнішньої цілі, перенаправлень або передачі cookie у S3 немає.
const gateway = 'http://gateway';
const fixture = JSON.parse(open('/tmp/contest.json'));
const { event_id: event, task_a: a, task_b: b, flag_a: flagA, flag_b: flagB, users, attachments } = fixture;
const boardPath = `/events/${encodeURIComponent(event)}/leaderboard`;
const taskPath = (task) => `/tasks/${encodeURIComponent(task)}`;
const wrong = `incorrect-${flagA}`;
const replayKey = 'bootstrap-wrong';
const mib = 1024 * 1024;
const sizes = [mib, 25 * mib];
const files = sizes.map((size) => attachments.find((file) => file.size_bytes === size));
function integer(name, fallback) {
    const n = Number(__ENV[name] || fallback);
    if (!Number.isSafeInteger(n) || n <= 0) throw new Error(`Некоректне значення ${name}`);
    return n;
}
const rate = integer('MIX_RATE', 20);
const seconds = integer('MIX_SECONDS', 60);
const burstUsers = integer('BURST_USERS', Math.min(16, users.length));
const faults = __ENV.FAULTS || 'both';
const workerAt = integer('WORKER_AT', Math.max(12, seconds - 58));
const apiAt = integer('API_AT', Math.max(34, seconds - 36));
const faultWindow = integer('FAULT_WINDOW_S'); // єдине значення від драйвера: зупинка + запас відновлення
if (!['both', 'worker', 'api', 'none'].includes(faults) || users.length < 6 || burstUsers < 2 ||
    burstUsers > users.length || new Set(users.map((u) => u.entry_id)).size !== users.length ||
    files.some((f) => !f || !/^[a-f0-9]{64}$/.test(f.sha256))) throw new Error('Непридатна фікстура або профіль');
const windows = [['worker', workerAt], ['api', apiAt]].filter(([key]) => faults === 'both' || faults === key);
const baselineEnd = Math.min(seconds, ...windows.map(([, at]) => at));
// Резервуємо окремі записи для виміру першого розв’язання: ніхто інший не подає від їх імені.
const blocks = Math.floor(seconds * rate / 10);
const sampleCount = Math.min(12, Math.floor((users.length - 2) / 2), blocks);
const baselineBlocks = Math.min(blocks, Math.max(1, Math.floor((baselineEnd - 2) * rate / 10)));
const early = windows.length ? Math.min(sampleCount, baselineBlocks, Math.max(2, Math.ceil(sampleCount / 2))) : sampleCount;
const freshUsers = new Map();
for (let k = 0; k < sampleCount; k++) {
    const block = k < early ? Math.floor(k * baselineBlocks / early) :
        baselineBlocks + Math.floor((k - early + 0.5) * (blocks - baselineBlocks) / (sampleCount - early));
    freshUsers.set(block, users[k + 1]);
}
const regularStart = 1 + sampleCount;
const control = users[0];
const maxVUs = Math.max(16, Math.min(128, rate * 2));

const mixSubmit = new Counter('mix_submit'), mixBoard = new Counter('mix_board'), mixCatalog = new Counter('mix_catalog');
const tech = new Rate('tech_failures'), healthyTech = new Rate('healthy_tech_failures'), baselineTech = new Rate('baseline_tech_failures');
const network = new Counter('network_errors'), server = new Counter('http_5xx'), semantic = new Counter('semantic_errors');
const apiA = new Counter('api_a'), apiB = new Counter('api_b');
const receiptMs = new Trend('receipt_ms', true), healthyReceipt = new Trend('healthy_receipt_ms', true), baselineReceipt = new Trend('baseline_receipt_ms', true);
const created = new Counter('ack_created'), replayed = new Counter('ack_replayed'), replayOK = new Counter('replay_verified');
const unlockOK = new Counter('unlock_verified'), controlOK = new Counter('control_ok');
const fresh = new Trend('freshness_ms', true), healthyFresh = new Trend('healthy_freshness_ms', true), baselineFresh = new Trend('baseline_freshness_ms', true);
const seen = new Counter('fresh_observations'), healthySeen = new Counter('healthy_fresh_observations'), freshTimeout = new Counter('fresh_timeouts');
const baselineSeen = new Counter('baseline_fresh_observations');
const pinnedOK = new Counter('pinned_verified'), latestOK = new Counter('latest_verified');
const linkMs = new Trend('burst_link_ms', true), waveReceipt = new Trend('burst_control_receipt_ms', true);
const downloads = new Counter('download_started'), downloaded = new Counter('download_ok'), aborted = new Counter('download_aborted');
const bytes = new Counter('download_bytes'), digestOK = new Counter('download_hashes_verified');
const ttfb = new Trend('download_ttfb_ms', true), downloadMs = new Trend('download_duration_ms', true);
const transferStart = new Trend('download_start_epoch_ms'), transferEnd = new Trend('download_end_epoch_ms');

const thresholds = {
    healthy_receipt_ms: ['p(95)<=500'], baseline_receipt_ms: ['p(95)<=500'],
    healthy_tech_failures: ['rate<0.01'], baseline_tech_failures: ['rate<0.01'],
    healthy_freshness_ms: ['p(95)<=5000'], baseline_freshness_ms: ['p(95)<=5000'],
    dropped_iterations: ['count==0'], semantic_errors: ['count==0'], control_ok: ['count==1'],
    fresh_timeouts: ['count==0'], healthy_fresh_observations: ['count>=2'], baseline_fresh_observations: ['count>=2'],
    mix_submit: ['count>0'], mix_board: ['count>0'], mix_catalog: ['count>0'],
    ack_created: ['count>0'], pinned_verified: ['count>0'], latest_verified: ['count>0'],
    api_a: ['count>0'], api_b: ['count>0'], download_ok: [`count==${burstUsers}`], download_hashes_verified: ['count==2'],
};
for (const node of ['A', 'B']) {
    // replay_verified перевіряє і той самий ID, і кінцевий вердикт incorrect із початкової спроби.
    thresholds[`replay_verified{node:${node}}`] = ['count>0'];
    thresholds[`unlock_verified{node:${node}}`] = ['count>0'];
}
for (const [key] of windows) {
    // Окремі ряди у summary: ці спостереження публікуємо, але не оцінюємо за порогом здорового стенда.
    thresholds[`tech_failures{window:${key}}`] = ['rate>=0'];
    thresholds[`receipt_ms{window:${key}}`] = ['p(95)>=0'];
}
export const options = {
    discardResponseBodies: true, systemTags: ['scenario', 'method', 'name', 'status'],
    summaryTrendStats: ['min', 'med', 'p(95)', 'max', 'count'], setupTimeout: '180s', thresholds,
    scenarios: {
        downloads: { executor: 'per-vu-iterations', exec: 'burst', vus: burstUsers, iterations: 1, maxDuration: '65s' },
        control: { executor: 'per-vu-iterations', exec: 'burstControl', vus: 1, iterations: 1, maxDuration: '55s' },
        mixed: { executor: 'constant-arrival-rate', exec: 'mixed', startTime: '3s', timeUnit: '1s',
            duration: `${seconds}s`, rate, preAllocatedVUs: Math.min(maxVUs, Math.max(8, Math.ceil(rate / 2))),
            maxVUs, gracefulStop: '30s' },
    },
};

function ensure(ok, reason) {
    if (!ok) { semantic.add(1, { reason }); return false; }
    return true;
}
function phase(start, end) {
    const first = exec.scenario.startTime;
    for (const [key, at] of windows) {
        if (start < first + (at + faultWindow) * 1000 && end >= first + at * 1000) return key;
    }
    return end < first + baselineEnd * 1000 || !windows.length ? 'baseline' : 'healthy';
}
function healthy(window) { return window === 'baseline' || window === 'healthy'; }
function technical(r) { return r.status === 0 || r.status >= 500 || Boolean(r.error_code && r.error_code < 1400); }
function request(method, path, user, name, { body = null, headers = {}, main = false } = {}) {
    if (user) { headers.Cookie = `competition_session=${user.token}`; headers['X-CSRF-Token'] = user.csrf; }
    const start = Date.now();
    const r = http.request(method, gateway + path, body, {
        headers, tags: { name }, redirects: 0, responseType: 'text', timeout: '5s',
    });
    const end = Date.now();
    const node = r.headers && r.headers['X-Ingress-Id'];
    if (!technical(r)) {
        if (node === 'A') apiA.add(1); else if (node === 'B') apiB.add(1); else ensure(false, 'ingress');
    }
    const window = main ? phase(start, end) : null;
    if (main) {
        const failed = technical(r);
        tech.add(failed, { window });
        if (healthy(window)) healthyTech.add(failed);
        if (window === 'baseline') baselineTech.add(failed);
        if (!r.status || (failed && r.status < 500)) network.add(1);
        if (r.status >= 500) server.add(1);
    }
    return { r, node, start, end, window };
}
function json(call, status) {
    if (technical(call.r)) return null;
    if (!ensure(call.r.status === status, 'http_status')) return null;
    try { const value = call.r.json(); return ensure(value && typeof value === 'object', 'json_object') ? value : null; }
    catch (_) { ensure(false, 'invalid_json'); return null; }
}
const recoveryRetries = new Counter('receipt_recovery_retries');
function submit(user, task, answer, key, replay = null, main = false) {
    const options = {
        body: JSON.stringify({ answer }), headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key }, main,
    };
    const started = Date.now();
    let call = request('POST', taskPath(task) + '/submissions', user, replay ? 'replay' : 'submit', options);
    // Тайм-аут клієнта не означає rollback. Як у формі браузера: одна спроба
    // відновити квитанцію з тим самим ключем, а не нове логічне подання.
    const uncertain = technical(call.r);
    if (uncertain) {
        recoveryRetries.add(1);
        call = request('POST', taskPath(task) + '/submissions', user, 'recover_receipt', options);
        if (technical(call.r)) return null;
        if (main) call.window = phase(started, call.end);
    }
    const status = call.r.status;
    if (!ensure(status === 200 || status === 202, 'receipt_http')) return null;
    const v = json(call, status);
    if (!ensure(v && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(v.id), 'receipt_id')) return null;
    // До решти перевірок: навіть несподівана, але підтверджена квитанція підлягає звірці з журналом.
    console.log(`ACK=${v.id}`);
    (status === 202 ? created : replayed).add(1);
    if (!ensure(v.status_url === `/submissions/${v.id}` && Number.isFinite(Date.parse(v.received_at)) &&
        (replay ? status === 200 && v.id === replay.id && v.received_at === replay.received_at && v.status === 'incorrect'
            : (status === 202 && v.status === 'pending') || (uncertain && status === 200 &&
                ['pending','correct','incorrect','already_solved'].includes(v.status))), 'receipt_contract')) return null;
    if (replay) replayOK.add(1, { node: call.node });
    if (main) {
        const elapsed = call.end - started;
        receiptMs.add(elapsed, { window: call.window });
        if (healthy(call.window)) healthyReceipt.add(elapsed);
        if (call.window === 'baseline') baselineReceipt.add(elapsed);
    } else if (key !== replayKey) waveReceipt.add(call.end - call.start);
    return v;
}
function verdict(user, receipt, task, expected) {
    if (!receipt) return false;
    const until = Date.now() + 15000;
    do {
        const view = json(request('GET', receipt.status_url, user, 'control_status'), 200);
        if (view) {
            if (!ensure(view.id === receipt.id && view.entry_id === user.entry_id && view.task_id === task &&
                view.received_at === receipt.received_at, 'status_identity')) return false;
            if (view.status !== 'pending') return ensure(view.status === expected, 'verdict');
        }
        sleep(0.15);
    } while (Date.now() < until);
    return ensure(false, 'verdict_timeout');
}
function detail(user, task, expected, main = false) {
    const call = request('GET', taskPath(task), user, 'catalog_detail', { main });
    const v = json(call, 200);
    if (!v) return false;
    const card = v.card, open = card && card.access_status === 'open';
    const ok = ensure(card && card.event_id === event && card.task_id === task &&
        (task === a ? card.unlock_rule === 'at_start' : card.unlock_rule === 'after_solve' && card.prerequisite_task_id === a) &&
        (!expected || card.access_status === expected) && (open ? typeof v.statement === 'string' && Array.isArray(v.attachments)
            : card.access_status === 'locked' && !('statement' in v) && !('attachments' in v)), 'task_visibility');
    if (ok && open && task === b) unlockOK.add(1, { node: call.node });
    return ok;
}
function page(number, version, main = false, bootstrap = false) {
    const call = request('GET', `${boardPath}?page=${number}${version ? '&version=' + version : ''}`, null,
        main ? (version ? 'pinned_page' : 'latest_page') : 'observe_page', { main });
    if (bootstrap && call.r.status === 404) return null; // До першої публікації це штатна відповідь.
    const v = json(call, 200);
    if (!v) return null;
    return ensure(v.event_id === event && v.page === number && Number.isSafeInteger(v.version) && v.version > 0 &&
        (!version || v.version === version) && Number.isFinite(Date.parse(v.built_at)) && v.final === false &&
        v.total_entries === users.length && Number.isSafeInteger(v.page_size) && v.page_size > 0 && Array.isArray(v.rows) &&
        v.rows.length === Math.max(0, Math.min(v.page_size, users.length - (number - 1) * v.page_size)) &&
        v.rows.every((row) => typeof row.entry_id === 'string' && Number.isInteger(row.solves) && row.solves >= 0 &&
            Number.isInteger(row.points) && row.points >= 0 && Number.isInteger(row.rank) && row.rank > 0), 'board_page') ? v : null;
}
function pageHash(p) {
    // Порядок ключів JSON не є частиною контракту; порядок рядків знімка — є.
    return crypto.sha256(JSON.stringify([p.event_id, p.version, p.built_at, p.final, p.page, p.page_size, p.total_entries,
        p.rows.map((row) => [row.entry_id, row.display_name, row.points, row.firsts, row.solves, row.rank])]), 'hex');
}
function issueLink(user, file, main = false) {
    const path = `${taskPath(a)}/attachments/${encodeURIComponent(file.attachment_id)}/link`;
    const call = request('POST', path, user, 'issue_link', { main });
    if (!main) linkMs.add(call.end - call.start);
    const link = json(call, 200);
    if (!link) return null;
    const prefix = `http://files:9000/competition-assets/events/${encodeURIComponent(event)}/tasks/${encodeURIComponent(a)}/${encodeURIComponent(file.attachment_id)}?`;
    const expires = Date.parse(link.expires_at);
    return ensure(typeof link.download_url === 'string' && link.download_url.startsWith(prefix) &&
        /[?&]X-Amz-Signature=[0-9a-f]{64}(?:&|$)/.test(link.download_url) && expires > call.end &&
        expires <= Date.parse(fixture.end_at), 'signed_link') ? link.download_url : null;
}

export function setup() {
    const wait = Date.parse(fixture.start_at) - Date.now();
    if (wait > 0) sleep(wait / 1000);
    for (const count of [semantic, network, server, aborted, freshTimeout]) count.add(0);
    if (!detail(control, b, 'locked')) throw new Error('Контрольний запис повинен бачити B закритим');
    const replay = submit(control, a, wrong, replayKey);
    if (!verdict(control, replay, a, 'incorrect')) throw new Error('Немає перевіреної початкової квитанції');
    const until = Date.now() + 12000;
    do {
        const p = page(1, null, false, true);
        if (p) {
            if (!ensure(p.rows.every((row) => row.solves === 0 && row.points === 0), 'initial_board')) break;
            return { replay, version: p.version, pageHash: pageHash(p) };
        }
        sleep(0.2);
    } while (Date.now() < until);
    throw new Error('Не вдалося закріпити початкову версію рейтингу');
}
export function burst() {
    const i = exec.scenario.iterationInTest, user = users[i], file = files[i % sizes.length];
    if (!detail(user, a, 'open')) return;
    const url = issueLink(user, file);
    if (!url) return;
    const verify = i < sizes.length; // Тримаємо в пам’яті не більше одного зразка кожного розміру.
    const start = Date.now();
    downloads.add(1); transferStart.add(start);
    let r;
    try {
        // Без throw k6 сам пише повний підписаний URL при мережевій помилці. Не виводимо виняток.
        r = http.get(url, { headers: { 'Accept-Encoding': 'identity' }, tags: { name: 's3_download' },
            redirects: 0, throw: true, timeout: '45s', responseType: verify ? 'binary' : 'none' });
    } catch (_) { r = null; }
    const end = Date.now();
    transferEnd.add(end); downloadMs.add(end - start);
    if (!r) { aborted.add(1); return; }
    if (r.status === 200 && !r.error_code) ttfb.add(r.timings.blocked + r.timings.sending + r.timings.waiting);
    if (r.status !== 200 || r.error_code || !ensure(Number(r.headers['Content-Length']) === file.size_bytes &&
        (!verify || (r.body && r.body.byteLength === file.size_bytes && crypto.sha256(r.body, 'hex') === file.sha256)), 'download_integrity')) {
        aborted.add(1); return;
    }
    downloaded.add(1); bytes.add(file.size_bytes);
    if (verify) digestOK.add(1);
}
export function burstControl(data) {
    if (!verdict(control, submit(control, a, flagA, 'burst-a'), a, 'correct') || !detail(control, b, 'open')) return;
    // Інший ключ того самого розв’язання — already_solved, а не повтор початкової квитанції.
    if (!verdict(control, submit(control, a, flagA, 'burst-a-again'), a, 'already_solved') ||
        !verdict(control, submit(control, b, flagB, 'burst-b'), b, 'correct')) return;
    // Послідовні однотипні звернення не прив’язують перевірку другого вузла до парності слоту 60/30/10.
    for (let i = 0; i < 4; i++) if (!submit(control, a, wrong, replayKey, data.replay)) return;
    for (let i = 0; i < 4; i++) if (!detail(control, b, 'open')) return;
    controlOK.add(1);
}
function observe(user, receipt) {
    if (!receipt) return;
    const start = Date.parse(receipt.received_at), until = Date.now() + 22000;
    do {
        let p = page(1, null);
        while (p) {
            if (p.rows.some((row) => row.entry_id === user.entry_id && row.solves === 1 && row.points > 0)) {
                const end = Date.now(), elapsed = end - start, window = phase(start, end);
                if (!ensure(elapsed >= 0, 'clock')) return;
                fresh.add(elapsed, { window }); seen.add(1);
                if (healthy(window)) { healthyFresh.add(elapsed); healthySeen.add(1); }
                if (window === 'baseline') { baselineFresh.add(elapsed); baselineSeen.add(1); }
                console.log(`FRESH=${start},${end}`);
                return;
            }
            // Усі ненульові бали перед нульовими. Наступні сторінки тільки тієї самої версії.
            if (p.page * p.page_size >= p.total_entries || p.rows.some((row) => !row.points) || Date.now() >= until) break;
            p = page(p.page + 1, p.version);
        }
        sleep(0.25);
    } while (Date.now() < until);
    freshTimeout.add(1);
}
export function mixed(data) {
    const i = exec.scenario.iterationInTest, block = Math.floor(i / 10), slot = i % 10;
    if (i === 0) console.log(`FIRST=${exec.scenario.startTime}`);
    // Рівно один основний HTTP-запит на відкриту ітерацію. Пробні GET спостерігача мають окремий тег.
    const user = users[regularStart + (block + slot) % (users.length - regularStart)];
    if (slot < 6) {
        mixSubmit.add(1);
        if (slot === 4) submit(control, a, wrong, replayKey, data.replay, true);
        else if (slot === 0 && freshUsers.has(block)) {
            const sample = freshUsers.get(block);
            observe(sample, submit(sample, a, flagA, `mix-${i}`, null, true));
        } else submit(user, a, slot % 2 === 0 ? flagA : wrong, `mix-${i}`, null, true);
    } else if (slot < 9) {
        mixBoard.add(1);
        const pinned = slot !== 7, p = page(1, pinned ? data.version : null, true);
        if (p && pinned && ensure(pageHash(p) === data.pageHash, 'pinned_content')) pinnedOK.add(1);
        if (p && !pinned && ensure(p.version >= data.version, 'latest_version')) latestOK.add(1);
    } else {
        mixCatalog.add(1);
        if (block % 3 === 0) issueLink(user, files[block % sizes.length], true);
        else if (block % 3 === 1) detail(user, a, 'open', true);
        else detail(control, b, Date.now() > exec.scenario.startTime + 15000 ? 'open' : null, true);
    }
}
export function handleSummary(summary) {
    return { stdout: `SUMMARY=${JSON.stringify(summary.metrics)}\n` };
}
