// P1: P1_KIND=link — POST посилання від учасників зі справжніми сесіями;
//     P1_KIND=download — GET байтів за підписаними URL напряму зі сховища.
// P1_EXEC=burst — кожен учасник один раз одночасно; P1_EXEC=rate — відкритий потік constant-arrival-rate.
import http from 'k6/http';
import exec from 'k6/execution';
import { Counter, Trend } from 'k6/metrics';

const kind = __ENV.P1_KIND;
const mode = __ENV.P1_EXEC;
const rate = Number(__ENV.P1_RATE || 0);
const seconds = Number(__ENV.P1_SECONDS || 0);
const data = JSON.parse(open(__ENV.P1_DATA));
const sessions = data.sessions || [];
const targets = data.targets || [];
const urls = data.urls || [];
const expected = Number(__ENV.P1_SIZE || 0);

const started = new Counter('p1_started');
const good = new Counter('p1_ok');
const bytes = new Counter('p1_bytes');
const net = new Counter('p1_network_errors');
const server = new Counter('p1_5xx');
const other = new Counter('p1_other_http');
const short = new Counter('p1_size_mismatch');
const startAt = new Trend('p1_start_epoch_ms');
const endAt = new Trend('p1_end_epoch_ms');

const scenario = mode === 'burst'
    ? { executor: 'per-vu-iterations', vus: sessions.length || urls.length, iterations: 1, maxDuration: '120s' }
    : { executor: 'constant-arrival-rate', rate, timeUnit: '1s', duration: `${seconds}s`,
        preAllocatedVUs: Math.max(8, Math.ceil(rate * (kind === 'download' ? 2 : 0.25))),
        maxVUs: Math.max(32, rate * (kind === 'download' ? 20 : 1)), gracefulStop: '30s' };

export const options = {
    discardResponseBodies: true,
    noCookiesReset: true,
    systemTags: ['scenario', 'status', 'method', 'name'],
    summaryTrendStats: ['min', 'med', 'p(95)', 'max', 'count'],
    scenarios: { p1: scenario },
};

function classify(r) {
    if (r.status === 0) net.add(1);
    else if (r.status >= 500) server.add(1);
    else if (r.status !== 200) other.add(1);
}

export default function () {
    const i = mode === 'burst' ? exec.vu.idInTest - 1 : exec.scenario.iterationInTest;
    if (i === 0) console.log(`P1_FIRST=${Date.now()}`);
    started.add(1);
    startAt.add(Date.now());
    let r;
    if (kind === 'link') {
        const s = sessions[i % sessions.length];
        const target = targets[i % targets.length];
        r = http.post(`${__ENV.P1_URL}/tasks/${encodeURIComponent(data.task_id)}/attachments/${target}/link`, null, {
            headers: { Cookie: `competition_session=${s.token}`, 'X-CSRF-Token': s.csrf },
            timeout: '10s', redirects: 0, tags: { name: 'issue_link' },
        });
        if (r.status === 200) good.add(1); else classify(r);
    } else {
        r = http.get(urls[i % urls.length], { timeout: '60s', redirects: 0, responseType: 'none', tags: { name: 'download' } });
        const length = Number(r.headers['Content-Length'] || -1);
        if (r.status === 200 && length === expected) { good.add(1); bytes.add(length); }
        else if (r.status === 200) short.add(1);
        else classify(r);
    }
    endAt.add(Date.now());
}

export function handleSummary(summary) {
    return { stdout: `P1_SUMMARY=${JSON.stringify(summary.metrics)}\n` };
}
