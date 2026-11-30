import http from 'k6/http';
import exec from 'k6/execution';
import { Counter } from 'k6/metrics';

const rate = Number(__ENV.P3_RATE);
const duration = Number(__ENV.P3_SECONDS);
const pages = Number(__ENV.P3_PAGES);
const base = `${__ENV.P3_URL}/events/${encodeURIComponent(__ENV.P3_EVENT)}/leaderboard?version=${__ENV.P3_VERSION}&page=`;
const started = new Counter('p3_started');
const good = new Counter('p3_ok');
const net = new Counter('p3_network_errors');
const server = new Counter('p3_5xx');
const other = new Counter('p3_other_http');

export const options = {
    discardResponseBodies: true,
    systemTags: ['scenario', 'status', 'method', 'name'],
    summaryTrendStats: ['med', 'p(95)', 'max'],
    scenarios: { reads: {
        executor: 'constant-arrival-rate', rate, timeUnit: '1s', duration: `${duration}s`,
        preAllocatedVUs: Math.max(8, Math.ceil(rate * 0.25)), maxVUs: Math.max(16, rate),
        gracefulStop: '3s',
    } },
};

export default function () {
    const page = (exec.scenario.iterationInTest % pages) + 1;
    started.add(1);
    const r = http.get(base + page, { timeout: '2s', redirects: 0, tags: { name: 'pinned_page' } });
    if (r.status === 200) good.add(1);
    else if (r.status === 0) net.add(1);
    else if (r.status >= 500) server.add(1);
    else other.add(1);
    if (__ENV.P3_NOTIFY === '1' && exec.scenario.iterationInTest === 0) console.log(`P3_FIRST=${Date.now()}`);
}

export function handleSummary(data) {
    return { stdout: `P3_SUMMARY=${JSON.stringify(data.metrics)}\n` };
}
