"""P2: парне порівняння 1×2 CPU та 2×1 CPU лише на приватному integrated Compose."""
import argparse
import hashlib
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from statistics import median
from uuid import UUID, uuid4

from integrated import LocalStack, ROOT, SERVICES, dump
from telemetry import Stats, command

SECONDS, USERS, PAIRS = 60, 80, 3
SINGLE = 'compose.p2-single.yaml'
CASES = ('spread', 'hot')
CASES_UA = {'spread': 'рівномірно', 'hot': 'гаряче завдання'}
UVICORN = ['python', '-m', 'uvicorn', '--factory', 'competition_engine.integrated.app:create_app',
           '--host', '0.0.0.0', '--port', '8000']


def epoch(stamp):
    return datetime.fromisoformat(stamp).timestamp()


def solo_nginx(path):
    # Не підтримуємо другу копію правил proxy: змінюється лише склад upstream.
    text = (ROOT/'nginx.integrated.conf').read_text(encoding='utf-8')
    text, removed = re.subn(r'^\s*server api-b:8000 [^;]+;\n', '\n', text, flags=re.M)
    if removed != 1 or 'api-b:' in text:
        raise ValueError('Не вдалося однозначно відокремити upstream B від конфігурації integrated.')
    path.write_text(text, encoding='utf-8', newline='\n')


def inspect_window(stack, nodes):
    """Знімаємо обидві границі вікна. Config.Env не записується: там є секрети."""
    names = ['api-a'] if nodes == 1 else ['api-a', 'api-b']
    wanted = 'A' if nodes == 1 else 'A,B'
    inventory = command(['docker', 'ps', '-a', '--no-trunc', '--filter',
                         f'label=com.docker.compose.project={stack.project}', '--format',
                         '{{.ID}} {{.Label "com.docker.compose.service"}}']).splitlines()
    api_ids = sorted(row.split()[0] for row in inventory if row.split()[-1].startswith('api-'))
    checks = {'only_expected_api_containers': len(api_ids) == len(names) and all(
        any(cid.startswith(stack.ids[n]) for cid in api_ids) for n in names)}
    targets = [*names, 'worker', 'publisher', 'observer']
    details = {}
    for svc, obj in zip(targets, json.loads(command(['docker', 'inspect', *(stack.ids[n] for n in targets)])), strict=True):
        cfg, host, state = obj['Config'], obj['HostConfig'], obj['State']
        env = dict(s.split('=', 1) for s in cfg['Env'] if '=' in s)
        details[svc] = d = {'expected_ingress_ids': env.get('EXPECTED_INGRESS_IDS'), 'started_at': state['StartedAt'],
                            'restart_count': obj['RestartCount'], 'running': state['Running'], 'id': obj['Id']}
        checks[f'{svc}_lifecycle'] = d['expected_ingress_ids'] == wanted and d['running'] and not d['restart_count']
        if svc in names:
            nano, quota, period = (host.get(k) or 0 for k in ('NanoCpus', 'CpuQuota', 'CpuPeriod'))
            cpu = nano / 1e9 if nano else quota / period if period > 0 and quota > 0 else None
            d.update(nano_cpus=nano, cpu_quota=quota, cpu_period=period, effective_cpus=cpu,
                     ingress_id=env.get('INGRESS_ID'), command=cfg['Cmd'], web_concurrency=env.get('WEB_CONCURRENCY', '1'),
                     db_pool_size=env.get('DB_POOL_SIZE'))
            checks[f'{svc}_quota_and_process'] = (cpu == 2/nodes and d['command'] == UVICORN and
                                                   d['ingress_id'] == svc[-1].upper() and d['web_concurrency'] == '1')
    conf = command(['docker', 'exec', stack.ids['gateway'], 'cat', '/etc/nginx/nginx.conf'])
    upstreams = re.findall(r'^\s*server (api-[a-z]+):8000\b', conf, re.M)
    checks['actual_upstreams'] = upstreams == names
    return {'containers': details, 'api_ids': api_ids, 'upstreams': upstreams, 'checks': checks,
            'nginx_content_sha256': hashlib.sha256(conf.encode()).hexdigest()}


class Comparison(LocalStack):
    def __init__(self, rate, seed):
        name = 'p2-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:8]
        super().__init__(name, 'rice-' + name.lower())
        self.root = self.out
        self.base_compose = self.compose.copy()
        self.rate, self.seed = rate, seed
        self.single_conf = self.private/'nginx.p2-single.conf'
        solo_nginx(self.single_conf)
        self.env['P2_NGINX_SINGLE'] = self.single_conf.as_posix()
        # Не підмінювати властивості досліду налаштуваннями іншого розгорнутого стенда.
        for key in ('COMPOSE_PROFILES', 'DB_POOL_SIZE', 'PUBLISH_INTERVAL_MS', 'LIFECYCLE_INTERVAL_MS',
                    'DRAIN_GRACE_MS', 'WORKER_BATCH_SIZE', 'WORKER_MAX_RETRIES', 'LEADERBOARD_PAGE_SIZE',
                    'FLAG_HMAC_KEY_VERSION', 'ATTACHMENT_LINK_TTL_S', 'ATTACHMENT_MAX_BYTES'):
            self.env.pop(key, None)

    def trial(self, case, pair, nodes, ordinal):
        slug = f'{ordinal:02}-{case}-pair{pair}-{nodes}api'
        self.out = self.root/slug
        self.out.mkdir()
        self.report = {'test': 'P2', 'trial': slug, 'project': self.project, 'date_utc': datetime.now(timezone.utc).isoformat(),
                       'case': case, 'pair': pair, 'nodes': nodes, 'rate': self.rate, 'seconds': SECONDS,
                       'users': USERS, 'seed': self.seed, 'passed': False}
        self.ids.clear(); self.disposable.clear(); self.samples.clear(); self.stop.clear()
        self.compose = self.base_compose + (['-f', SINGLE] if nodes == 1 else [])
        print(f'P2 {ordinal:02}/12: {case}, пара {pair}, API × {nodes} → {self.out}', flush=True)
        try:
            self.boot(build=ordinal == 1, services=[s for s in SERVICES if nodes == 2 or s != 'api-b'])
            topology = self.report['topology_before'] = inspect_window(self, nodes)
            if not all(topology['checks'].values()):
                raise RuntimeError('Фактична топологія не відповідає плану; навантаження не запускалося.')
            fixture = self.probe('seed', self.name, USERS, SECONDS+20, '--p2', timeout=240)
            self.report['event'] = {k: fixture[k] for k in ('event_id', 'start_at', 'end_at')}
            self.report['tasks_in_order'] = [t['task_id'] for t in fixture['tasks']]
            self.measure(case, nodes, fixture)
        except Exception as exc:
            self.report['error'] = f'{type(exc).__name__}: {exc}'
            raise
        finally:
            dump(self.out/'summary.json', self.report)
            # Тільки наші одноразові контейнери, мережа й томи. Образ складався один раз на всю серію.
            try:
                if self.disposable:
                    command(['docker', 'rm', '-f', *self.disposable])
            finally:
                self.compose_run('down', '--volumes', '--remove-orphans', quiet=True, timeout=90)
        return self.report

    def measure(self, case, nodes, fixture):
        cid, eid = self.ids['k6'], fixture['event_id']
        command(['docker', 'exec', '-i', cid, 'sh', '-c', 'umask 077; cat > /tmp/contest.json'], input=json.dumps(fixture))
        settings = {'MIX_RATE': self.rate, 'MIX_SECONDS': SECONDS, 'P2_CASE': case, 'P2_NODES': nodes, 'P2_SEED': self.seed}
        cmd = ['docker', 'exec']
        for k, v in settings.items():
            cmd.extend(['-e', f'{k}={v}'])
        cmd.extend([cid, 'k6', 'run', '--quiet', '--log-format', 'raw', '--log-output', 'stdout',
                    '--out', 'json=/tmp/window.json.gz', '/load/p2.js'])
        acks = []
        first = metrics = None
        deadline = epoch(fixture['end_at'])
        with Stats(self.ids, self.out/'resources.jsonl') as stats, ThreadPoolExecutor(max_workers=1) as pool:
            watcher = pool.submit(self.monitor, eid, '--nodes', str(nodes))
            try:
                # Не зберігаємо довільний stdout k6: читаємо лише обумовлені маркери.
                with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding='utf-8',
                                      errors='replace', cwd=ROOT) as proc:
                    for line in proc.stdout:
                        key, _, value = line.strip().partition('=')
                        if key == 'ACK':
                            acks.append(str(UUID(value)))
                        elif key == 'FIRST':
                            if first is not None:
                                raise ValueError('Генератор повернув кілька початків одного вікна.')
                            first = int(value)/1000
                        elif key == 'SUMMARY':
                            metrics = json.loads(value)
                    code = proc.wait()
                self.report.update(k6_exit=code, window_start_epoch=first, ack_responses=len(acks))
                dump(self.out/'receipts.json', acks)
                if metrics is not None:
                    dump(self.out/'k6-summary.json', metrics)
                command(['docker', 'cp', cid+':/tmp/window.json.gz', str(self.out/'k6-timeseries.json.gz')])
                if first is None or metrics is None:
                    raise RuntimeError(f'Неповний вивід генератора: код {code}, FIRST={first is not None}, SUMMARY={metrics is not None}.')
                self.report['resources'] = stats.summary(first, first+SECONDS)
                self.report['telemetry_errors'] = len(stats.errors)
                watcher.result(timeout=max(5, deadline-time.time()+65))
            finally:
                self.stop.set()
        self.report['topology_after'] = inspect_window(self, nodes)
        audit = self.probe('verify', eid, '--p2', data=json.dumps(sorted(set(acks))))
        self.report['verification'] = audit
        self.conclude(metrics, acks, first, deadline)

    def conclude(self, metrics, acks, start, deadline):
        r = self.report
        audit, nodes, tasks = r['verification'], r['nodes'], r['tasks_in_order']
        def count(name):
            return int(metrics.get(name, {}).get('values', {}).get('count', 0))
        raw = {m: count(m) for m in ('mix_submit', 'mix_board', 'mix_catalog', 'ack_created', 'ack_replayed',
                                     'replay_verified', 'network_errors', 'http_5xx', 'semantic_errors', 'api_a', 'api_b',
                                     'http_reqs', 'iterations', 'dropped_iterations')}
        started = sum(raw[m] for m in ('mix_submit', 'mix_board', 'mix_catalog'))
        total = self.rate*SECONDS
        receipt = metrics['receipt_ms']['values']
        end = start+SECONDS
        rows = [s for s in self.samples if start <= s['time'] < end]
        before = next((s for s in reversed(self.samples) if s['time'] <= start), None)
        after = next((s for s in self.samples if s['time'] >= end), None)
        if not rows or before is None or after is None:
            raise RuntimeError('Немає SQL-вибірок до, протягом та після вимірюваного вікна.')
        last = self.samples[-1]
        waiters = [row['postgres']['lock_waiting_sessions'] for row in rows]
        lock = {'samples': len(rows), 'with_waiters': sum(bool(x) for x in waiters), 'peak_waiters': max(waiters),
                'mean_waiters': sum(waiters)/len(waiters), 'bracket_start_epoch': before['time'],
                'bracket_end_epoch': after['time'], 'deadlocks_delta': after['postgres']['deadlocks']-before['postgres']['deadlocks'],
                'deadlocks_full_delta': last['postgres']['deadlocks']-self.samples[0]['postgres']['deadlocks']}
        queue = {'peak_pending': max(s['pending'] for s in rows), 'peak_pending_full': max(s['pending'] for s in self.samples),
                 'max_oldest_pending_s': max(s['oldest_pending_s'] or 0 for s in rows), 'final_pending': last['pending'],
                 'final_processing_error': last['processing_error'], 'final_state': last['state'],
                 'drain_after_window_s': max(0., float(audit['db_last_checked_epoch'])-end) if audit.get('db_last_checked_epoch') is not None else None}
        task_hits = [count(f'submit_task_{i}') for i in range(len(tasks))]
        task_new = [count(f'new_task_{i}') for i in range(len(tasks))]
        db_hits = [audit['task_attempts'].get(t, 0)-1 for t in tasks]  # окремо від восьми setup POST
        tech = metrics['tech_failures']['values']['rate']
        r.update(counts=raw, started_ops_s=started/SECONDS, helper_http=raw['http_reqs']-started,
                 receipt_p50_ms=receipt['med'], receipt_p95_ms=receipt['p(95)'], receipt_samples=receipt['count'],
                 technical_error_fraction=tech, postgres=lock, queue=queue, task_hits=task_hits, task_created=task_new,
                 db_measured_task_counts=db_hits, unique_acks=len(set(acks)), end_to_deadline_s=deadline-end,
                 threshold_failures=[f'{m}: {k}' for m, stat in metrics.items() for k, condition in stat.get('thresholds', {}).items()
                                     if not condition['ok']])
        checks = r['checks'] = {
            'topology_stable': r['topology_before'] == r['topology_after'] and all(r['topology_after']['checks'].values()),
            'ingress_headers': raw['api_a'] > 0 and ((raw['api_b'] > 0) if nodes == 2 else raw['api_b'] == 0),
            'window_before_deadline': 0 <= deadline-end <= 6,
            'open_mix': [raw[m] for m in ('mix_submit', 'mix_board', 'mix_catalog')] == [total*6//10, total*3//10, total//10],
            'all_generated': raw['dropped_iterations'] == 0 and started == total,
            'all_receipts': len(acks) == len(tasks) + raw['mix_submit'] and len(set(acks)) == len(tasks)+raw['ack_created']
                            and raw['ack_replayed'] == raw['replay_verified'] == total//10,
            'task_counts': db_hits == task_new and sum(task_hits) == raw['mix_submit'] and sum(task_new) == raw['ack_created'],
            'concentration': (task_hits[0] > sum(task_hits)/2 and db_hits[0] > sum(db_hits)/2) if r['case'] == 'hot' else
                             (len(tasks) == 8 and min(task_hits) > 0 and max(task_hits) < sum(task_hits)/4),
            'slo_receipt_and_errors': receipt['count'] > 0 and receipt['p(95)'] <= 500 and tech < 0.01,
            'k6_semantics': r['k6_exit'] == 0 and not r['threshold_failures'] and not raw['semantic_errors'],
            'sampled_all_containers': not r['telemetry_errors'] and all(v['samples'] for v in r['resources'].values()),
            'drained': last['time'] >= deadline and last['state'] == 'finished' and last['pending'] == last['processing_error'] == 0,
            'reconciliation': audit['ok'] and audit['final_snapshots'] == 1 and audit['ack_without_journal'] == audit['journal_without_ack'] == 0,
        }
        r['passed'] = all(checks.values())
        r['measurement_complete'] = (r['k6_exit'] in (0, 99) and checks['topology_stable'] and checks['ingress_headers']
                                     and checks['window_before_deadline'] and checks['sampled_all_containers'])
        print(f'{r["trial"]}: вимір {"повний" if r["measurement_complete"] else "неповний"}, '
              f'p95={r["receipt_p95_ms"]:.1f} мс, технічні={tech:.2%}, dropped={raw["dropped_iterations"]}, '
              f'peak pending={queue["peak_pending"]}, audit={audit["ok"]}, усі критерії={r["passed"]}', flush=True)


def chart(out, trials):
    """Кожне вікно — окремий стовпчик; невдалі виміри не фільтруються."""
    rows = [r for r in trials if 'receipt_p95_ms' in r]
    height = 64+len(rows)*26
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 {height}" role="img">',
           '<title>P2: p95 часу до квитанції кожного вікна у мілісекундах</title>',
           '<style>text{font:14px sans-serif;fill:#172335}</style>',
           f'<rect width="720" height="{height}" fill="white"/>',
           '<text x="12" y="23">Час до квитанції, p95 (мс) · синій: 1 × 2 CPU; зелений: 2 × 1 CPU</text>']
    high = max([1]+[r['receipt_p95_ms'] for r in rows])
    for i, r in enumerate(rows):
        y = 40+26*i
        w = 330*r['receipt_p95_ms']/high
        fill = '#24659c' if r['nodes'] == 1 else '#18745f'
        svg.extend([f'<text x="12" y="{y+13}">{r["trial"]}</text>',
                    f'<rect x="212" y="{y}" width="{w:.1f}" height="16" fill="{fill}"/>',
                    f'<text x="{220+w:.1f}" y="{y+13}">{r["receipt_p95_ms"]:.1f} мс</text>'])
    (out/'receipt-p95.svg').write_text('\n'.join([*svg, '</svg>']), encoding='utf-8')


def write_report(suite, trials):
    out = suite.root
    measured = [t for t in trials if t.get('measurement_complete')]
    complete = len(measured) == 2*len(CASES)*PAIRS
    passed = complete and all(t['passed'] for t in trials)
    groups = {}
    for case in CASES:
        for nodes in (1, 2):
            group = [t for t in measured if t['case'] == case and t['nodes'] == nodes]
            if not group:
                continue
            lat = [t['receipt_p95_ms'] for t in group]
            groups[f'{case}-{nodes}'] = {
                'trials': [t['trial'] for t in group], 'passed': sum(t['passed'] for t in group),
                'median_of_p95_ms': median(lat), 'min_p95_ms': min(lat), 'max_p95_ms': max(lat),
                'median_p50_ms': median(t['receipt_p50_ms'] for t in group),
                'median_started_ops_s': median(t['started_ops_s'] for t in group),
                'median_api_cpu_percent_sum': median(sum(t['resources'][s]['mean_cpu_percent']
                    for s in ('api-a', 'api-b') if s in t['resources']) for t in group),
                'peak_queue': max(t['queue']['peak_pending'] for t in group),
                'lock_samples_nonzero': sum(t['postgres']['with_waiters'] for t in group),
                'lock_samples': sum(t['postgres']['samples'] for t in group)}
    pairs = []
    for case in CASES:
        for pair in range(1, PAIRS+1):
            sides = {t['nodes']: t for t in measured if t['case'] == case and t['pair'] == pair}
            if set(sides) != {1, 2}:
                continue
            a, b = sides[1], sides[2]
            pairs.append({'case': case, 'pair': pair, 'one': a['trial'], 'two': b['trial'],
                          'p95_two_minus_one_ms': b['receipt_p95_ms']-a['receipt_p95_ms'],
                          'identical_task_mix': a['task_hits'] == b['task_hits']})
    result = {'test': 'P2', 'suite': suite.name, 'trial_count_planned': 12, 'measurement_complete': complete,
              'passed': passed, 'rate': suite.rate, 'seconds': SECONDS, 'users': USERS, 'seed': suite.seed,
              'single_override_sha256': hashlib.sha256((ROOT/SINGLE).read_bytes()).hexdigest(),
              'groups': groups, 'pairs': pairs, 'trials': [
                  {k: t[k] for k in ('trial', 'pair', 'case', 'nodes', 'measurement_complete', 'passed', 'error') if k in t}
                  | {'evidence': f'{t["trial"]}/summary.json'} for t in trials]}
    if complete and not all(p['identical_task_mix'] for p in pairs):
        result['passed'] = False
    dump(out/'comparison.json', result)
    chart(out, trials)
    lines = ['# P2: фініш на одному та двох API', '',
             f'Серія `{suite.name}`: **{len(measured)} / 12** повних незалежних вимірів; '
             f'усі критерії пройдено у **{sum(t["passed"] for t in trials)} / 12**. '
             'Неповний вимір не є виміряною межею; перевищення SLO за наявних сирих даних не вилучає вікно.', '',
             f'Ціль {suite.rate} основних оп./с × {SECONDS} с; {USERS} облікових записів, seed {suite.seed}. '
             'API отримують рівно 2 CPU сумарно; по одному процесу uvicorn на репліку. '
             'Другий API додає другий процес і незалежний набір пулів каталогу, приймання та заліку '
             'з тим самим DB_POOL_SIZE=6 для кожної репліки (не обмеження на ВСІ з’єднання). '
             'Це порівняння розгортань, а не ізольований експеримент зі зміною лише планування CPU. '
             'Генератор k6 — інший контейнер тієї самої локальної Docker-мережі, спільний хост.', '',
             '[Метод та критерії](../../P2.md) · [машиночитаний підсумок](comparison.json)', '']
    first = next((t for t in trials if 'environment' in t), None)
    if first:
        meta = first['environment']; hw = meta['host']; engine = meta['engine']
        lines.extend([f'Версія `{meta["git_commit"]}`, SHA-256 джерел `{meta["source_sha256"]}`; '
                      f'{hw["cpu_model"]}, RAM хоста {(hw.get("ram_bytes") or 0)/2**30:.1f} GiB; '
                      f'Docker: {engine["NCPU"]} логічних CPU, {engine["MemTotal"]/2**30:.1f} GiB, '
                      f'драйвер {engine["Driver"]}. Фізичний диск, RAM і ліміти кожного контейнера — '
                      f'[у першій інвентаризації]({first["trial"]}/summary.json).', ''])
    lines += ['![p95 кожного вікна](receipt-p95.svg)', '',
              '|Вікно (сирі дані)|Mix старт/с|POST / рейтинг / каталог|HTTP поза міксом|p50 / p95 квит., мс|Техн., %|Мережа / 5xx / dropped|ACK відповіді / унікальні|Ingress A / B|Вимір / SLO¹ / звірка|',
              '|---|---:|---|---:|---|---:|---|---|---|---|']
    for t in trials:
        d = t['trial']
        if 'checks' not in t:
            lines.append(f'|[{d}]({d}/summary.json)|—|—|—|—|—|—|—|—|неповний|')
            continue
        c = t['counts']
        flags = ['так' if flag else 'ні' for flag in (t['measurement_complete'], t['checks']['slo_receipt_and_errors'], t['verification']['ok'])]
        lines.append(f'|[{d}]({d}/summary.json)|{t["started_ops_s"]:.2f}|{c["mix_submit"]} / {c["mix_board"]} / {c["mix_catalog"]}|'
                     f'{t["helper_http"]}|{t["receipt_p50_ms"]:.1f} / {t["receipt_p95_ms"]:.1f}|{100*t["technical_error_fraction"]:.3f}|'
                     f'{c["network_errors"]} / {c["http_5xx"]} / {c["dropped_iterations"]}|{t["ack_responses"]} / {t["unique_acks"]}|'
                     f'{c["api_a"]} / {c["api_b"]}|{" / ".join(flags)}|')
    lines += ['', '¹ SLO у цій колонці: p95 квитанції ≤500 мс та технічних відмов <1%. Пропуски, пороги k6, '
              'надійність, семантика та звірка — окремі перевірки, не тотожні SLO.', '',
              '|Вікно|Pending пік / в кінці аудиту|Доробка після вікна, с|Lock-зрізи з очікуванням / усі (пік сесій)|Δ deadlocks|CPU середній %, A / B / PG / worker / k6|Кожний первинний артефакт|',
              '|---|---|---:|---|---:|---|---|']
    for t in trials:
        if 'checks' not in t:
            continue
        d, q, pg = t['trial'], t['queue'], t['postgres']
        cpu = ' / '.join(f'{t["resources"][s]["mean_cpu_percent"]:.1f}' if t['resources'].get(s, {}).get('samples') else '—'
                         for s in ('api-a', 'api-b', 'postgres', 'worker', 'k6'))
        drain = '—' if q['drain_after_window_s'] is None else f'{q["drain_after_window_s"]:.3f}'
        lines.append(f'|{d}|{q["peak_pending"]} / {q["final_pending"]}|{drain}|{pg["with_waiters"]} / {pg["samples"]} '
                     f'({pg["peak_waiters"]})|{pg["deadlocks_delta"]}|{cpu}|[Docker]({d}/resources.jsonl), '
                     f'[БД]({d}/queue.jsonl), [k6]({d}/k6-summary.json), [ряд метрик]({d}/k6-timeseries.json.gz), '
                     f'[ACK]({d}/receipts.json)|')
    lines += ['', '## Порівняння', '',
              '|Розподіл|API|Повних / усі критерії|Медіана p95 (розкид min–max), мс|Медіана CPU API сумарно, %²|Pending пік|Зрізи з lock wait|',
              '|---|---:|---|---|---:|---:|---|']
    for key, g in groups.items():
        case, n = key.split('-')
        lines.append(f'|{CASES_UA[case]}|{n}|{len(g["trials"])} / {g["passed"]}|{g["median_of_p95_ms"]:.1f} '
                     f'({g["min_p95_ms"]:.1f}–{g["max_p95_ms"]:.1f})|{g["median_api_cpu_percent_sum"]:.1f}|'
                     f'{g["peak_queue"]}|{g["lock_samples_nonzero"]}/{g["lock_samples"]}|')
    lines += ['', '² 100% Docker CPU ≈ одне повністю зайняте логічне ядро, API-бюджет = 200%. '
              'Медіана p95 обчислена з p95 окремих вікон; це не перцентиль об’єднаних запитів.', '']
    for case in CASES:
        subset = [p for p in pairs if p['case'] == case]
        if subset:
            deltas = [p['p95_two_minus_one_ms'] for p in subset]
            lines.append(f'- {CASES_UA[case].capitalize()}: парні різниці p95 (два API мінус один, мс): '
                         + ', '.join(f'{v:+.1f}' for v in deltas) + f'; медіана {median(deltas):+.1f} мс. '
                         + ('Розподіли подань за завданнями в парах однакові.' if all(p['identical_task_mix'] for p in subset)
                            else 'Розподіли подань НЕ збігаються в усіх парах.'))
    if measured:
        peak = max(t['queue']['peak_pending'] for t in measured)
        waits = sum(t['postgres']['with_waiters'] for t in measured)
        dead = sum(t['postgres']['deadlocks_delta'] for t in measured)
        lines += ['', f'**Про вузьке місце.** Найбільша спостережена черга у вимірюваних вікнах — {peak}; '
                  f'зрізів із сесіями в очікуванні Lock — {waits}, приріст deadlocks — {dead}. '
                  'Зрізи раз на ≈1 с не виявляють усі короткі очікування. '
                  'Одна фіксована інтенсивність порівнює час відповіді, але не встановлює причину насичення або '
                  'максимальну пропускну здатність. Порівнюйте чергу, CPU PostgreSQL, worker і генератора вище, а не лише p95.']
    (out/'report.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rate', type=int, default=40, help='Ціль первинних операцій/с, без setup і діагностики')
    parser.add_argument('--seed', type=int, default=17, help='Однаковий seed розподілу для всіх 12 вікон')
    args = parser.parse_args()
    if not (10 <= args.rate <= 60 and 0 <= args.seed < 2**32):
        parser.error('Локальний профіль: 10–60 оп./с, seed — беззнакове 32-бітове число.')
    runtime = ROOT/'.runtime'
    runtime.mkdir(exist_ok=True)
    lock = runtime/'p2-active'
    try:
        lock.mkdir()
    except FileExistsError:
        parser.exit(2, f'Є активний або незавершений P2; див. {lock}. Інший прогін не запускали.\n')
    try:
        if command(['docker', 'ps', '-q', '--filter', 'ancestor=grafana/k6:1.0.0']):
            raise RuntimeError('Уже працює контейнер k6; не запускаємо паралельне навантаження.')
        suite = Comparison(args.rate, args.seed)
        trials = []
        (lock/'project').write_text(suite.project, encoding='ascii')
        print(f'Серія: {suite.root}', flush=True)
        try:
            for kind, case in enumerate(CASES):
                for pair in range(1, PAIRS+1):
                    for nodes in ((1, 2) if (pair+kind) % 2 else (2, 1)):
                        try:
                            suite.trial(case, pair, nodes, len(trials)+1)
                        finally:
                            trials.append(suite.report)
                            result = write_report(suite, trials)
        finally:
            # Якщо демон недоступний під час down, лишаємо приватні параметри для адресного прибирання.
            remaining = command(['docker', 'ps', '-aq', '--filter', f'label=com.docker.compose.project={suite.project}'])
            if not remaining:
                suite.single_conf.unlink()
                (suite.private/'compose.env').unlink()
                suite.private.rmdir()
        print(f'Підсумок: {suite.root / "report.md"}', flush=True)
        return 0 if result['passed'] else 1
    finally:
        (lock/'project').unlink(missing_ok=True)
        lock.rmdir()


if __name__ == '__main__':
    raise SystemExit(main())
