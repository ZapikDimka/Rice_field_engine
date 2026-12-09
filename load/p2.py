"""python load/p2.py --project rice-integrated — з кореня репозиторію, на запущеному профілі integrated."""
import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from p2_report import render
from telemetry import ROOT, Stats, command, environment

LOAD = Path(__file__).resolve().parent
TOPOLOGIES = {'one': ('api-a',), 'two': ('api-a', 'api-b')}
MIXES = ('mixed', 'hot')
LADDER = (10, 50, 100, 250)
SERVICES = ('api-a', 'api-b', 'worker', 'publisher', 'postgres', 'redis')
PG = ['psql', '-XAtq', '-U', 'competition', '-d', 'competition', '-F', '|']
PG_STAT = ('xact_commit', 'xact_rollback', 'deadlocks', 'blks_read', 'blks_hit', 'tup_returned', 'tup_fetched',
           'tup_inserted', 'tup_updated', 'tup_deleted')


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


class Monitor:
    """Черга та очікування блокувань кожні 0,5 с — psql усередині postgres, не в API, що вимірюється."""

    def __init__(self, pg_id, event, stop_file, max_seconds):
        if not re.fullmatch(r'[A-Za-z0-9_-]+', event):
            raise ValueError('Неочікуваний ID події')
        query = ("SELECT extract(epoch FROM clock_timestamp()), "
                 "count(*) FILTER (WHERE status='pending'), count(*) FILTER (WHERE status='processing_error'), "
                 "(SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock'), "
                 "(SELECT count(*) FROM pg_stat_activity WHERE state='active' AND pid <> pg_backend_pid()) "
                 f"FROM submissions WHERE event_id='{event}'")
        loop = (f'end=$(( $(date +%s) + {int(max_seconds)} )); rm -f {stop_file}; '
                f'while [ ! -f {stop_file} ] && [ $(date +%s) -lt $end ]; do '
                f'{shlex.join([*PG, "-c", query])}; sleep 0.5; done; rm -f {stop_file}')
        self.pg_id, self.stop_file = pg_id, stop_file
        self.rows = []
        self.proc = subprocess.Popen(['docker', 'exec', pg_id, 'sh', '-c', loop], stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, encoding='utf-8', errors='replace', cwd=ROOT)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        for line in self.proc.stdout:
            parts = line.strip().split('|')
            if len(parts) == 5:
                try:
                    t, pending, errors, locks, active = float(parts[0]), *map(int, parts[1:])
                except ValueError:
                    continue
                self.rows.append({'time': t, 'pending': pending, 'processing_error': errors,
                                  'lock_waiters': locks, 'active_backends': active})

    def wait_drained(self, since, timeout):
        """Секунди від кінця потоку k6 до першої вибірки з порожньою чергою, або None."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            done = [r for r in self.rows if r['time'] >= since and r['pending'] == 0]
            if done:
                return done[0]['time'] - since
            time.sleep(0.25)
        return None

    def stop(self):
        command(['docker', 'exec', self.pg_id, 'touch', self.stop_file])
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.thread.join(timeout=2)

    def summary(self, start, end):
        rows = [r for r in self.rows if start <= r['time'] <= end]
        return {'samples': len(rows),
                'max_pending': max((r['pending'] for r in rows), default=None),
                'max_lock_waiters': max((r['lock_waiters'] for r in rows), default=None),
                'mean_lock_waiters': sum(r['lock_waiters'] for r in rows) / len(rows) if rows else None,
                'max_active_backends': max((r['active_backends'] for r in rows), default=None),
                'max_processing_error': max((r['processing_error'] for r in rows), default=None)}


class Run:
    def __init__(self, args):
        self.args = args
        self.run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:6]
        self.out = args.out / self.run_id
        self.out.mkdir(parents=True, exist_ok=False)
        self.compose = ['docker', 'compose', '-f', 'compose.integrated.yaml', '-p', args.project,
                        '--profile', 'integrated', '--profile', 'load']
        self.prefix = 'P2-' + self.run_id
        self.data = {'run_id': self.run_id, 'project': args.project, 'profile': 'integrated', 'evidence': 'інтегрований',
                     'cpu_budget': args.cpu_budget, 'participants': args.participants, 'tasks': args.tasks,
                     'mix': {'submissions': 0.6, 'leaderboard': 0.3, 'catalog': 0.1,
                             'correct_share': 1 / args.correct_every, 'retry_share': 1 / args.retry_every,
                             'hot_task_share': 0.9},
                     'thresholds': {'receipt_p95_ms': args.receipt_p95_ms, 'technical_error_fraction_exclusive': 0.01,
                                    'dropped_iterations_max': 0, 'drain_timeout_s': args.drain_timeout,
                                    'freshness_p95_s': 5},
                     'calibration_seconds': args.calibration_seconds, 'main_seconds': args.main_seconds,
                     'repeats': args.repeats, 'windows': []}
        self.probe_script = (LOAD / 'p2_probe.py').read_text(encoding='utf-8')

    # --- службові виклики --------------------------------------------------------------------------
    def probe(self, action, target, *args, timeout=180):
        return json.loads(command(['docker', 'exec', '-i', self.ids['api-a'], 'python', '-', action, target,
                                   *map(str, args)], input=self.probe_script, timeout=timeout))

    def push(self, name, payload):
        """Токени сесій — лише у /tmp контейнера k6, не на диску хоста."""
        command(['docker', 'exec', '-i', self.ids['k6'], 'sh', '-c', f'cat > /tmp/{name}.json'],
                input=json.dumps(payload))
        return f'/tmp/{name}.json'

    def pg_stat(self):
        cols = ','.join(PG_STAT)
        line = command(['docker', 'exec', self.ids['postgres'], *PG, '-c',
                        f'SELECT extract(epoch FROM clock_timestamp()),{cols} FROM pg_stat_database '
                        'WHERE datname=current_database()'])
        values = line.split('|')
        return {'time': float(values[0]), **{k: int(v) for k, v in zip(PG_STAT, values[1:])}}

    def set_cpus(self, topology):
        """Явний сумарний бюджет CPU вузлів, що отримують потік: 1×B або 2×B/2. Простоює лише api-b у режимі one."""
        budget = self.args.cpu_budget
        plan = {'api-a': budget} if topology == 'one' else {'api-a': budget / 2, 'api-b': budget / 2}
        for svc, cpus in plan.items():
            command(['docker', 'update', '--cpus', f'{cpus:g}', self.ids[svc]])
        return {svc: self.nano_cpus(svc) / 1e9 for svc in ('api-a', 'api-b')}

    def nano_cpus(self, svc):
        return int(command(['docker', 'inspect', '--format', '{{.HostConfig.NanoCpus}}', self.ids[svc]]))

    def checkpoint(self):
        save(self.out / 'summary.json', self.data)

    # --- хід досліду -------------------------------------------------------------------------------
    def start(self):
        print(f'P2 {self.run_id}: {self.out}', flush=True)
        self.ids = {}
        for svc in SERVICES:
            cid = command([*self.compose, 'ps', '--status', 'running', '-q', svc])
            if not re.fullmatch('[0-9a-f]{12,64}', cid):
                raise RuntimeError(f'Потрібен один запущений {svc} у проєкті {self.args.project}')
            self.ids[svc] = cid
        original = {svc: self.nano_cpus(svc) for svc in ('api-a', 'api-b')}
        self.data['original_nano_cpus'] = original
        cid = command([*self.compose, 'run', '-d', '--no-deps', '--entrypoint', 'sh', 'k6', '-c', 'exec sleep 14400'],
                      timeout=180)
        self.ids['k6'] = cid.splitlines()[-1]
        try:
            self.data['environment'] = environment(self.ids, self.args.disk)
            self.data['environment']['compose_integrated_sha256'] = hashlib.sha256(
                (ROOT / 'compose.integrated.yaml').read_bytes()).hexdigest()
            self.data['generator'] = {'placement': 'контейнер у мережі Compose на тому самому Docker Engine; '
                                                   'запити напряму на вузли API, без Nginx',
                                      'k6_version': command(['docker', 'exec', self.ids['k6'], 'k6', 'version'])}
            self.checkpoint()
            with Stats(self.ids, self.out / 'resources.jsonl') as self.stats:
                self.measure()
                self.data['telemetry_warnings'] = self.stats.errors
            self.checkpoint()
            render(self.data, self.out)
            print(f'Підсумок: {self.out / "report.md"}', flush=True)
        except BaseException as exc:
            self.data['interrupted'] = str(exc)
            self.checkpoint()
            raise
        finally:
            for svc, nano in original.items():  # 0 = без ліміту, як було до прогону
                command(['docker', 'update', '--cpus', f'{nano / 1e9:g}', self.ids[svc]])
            command(['docker', 'rm', '-f', self.ids['k6']])

    def measure(self):
        print(f'Seed: {self.args.participants} учасників і сесії.', flush=True)
        seeded = self.probe('seed', self.prefix, '--participants', self.args.participants)
        self.data['dataset'] = {'participants': seeded['participants'], 'tasks_per_event': self.args.tasks,
                                'event_per_window': True}
        self.sessions = self.push('p2-sessions', {'sessions': seeded['sessions']})
        self.checkpoint()

        passing = {}

        def calibrate(rate):
            rows = [self.window('calibration', topology, 'mixed', rate, self.args.calibration_seconds, 0)
                    for topology in TOPOLOGIES]
            passing[rate] = {r['topology']: r['passed'] for r in rows}

        if self.args.main_rate is None:
            print('Калібрування: змішаний потік, один і два вузли.', flush=True)
            for rate in LADDER:
                calibrate(rate)
                if not any(passing[rate].values()):
                    break  # вищі сходинки після відмови обох конфігурацій не дають нової інформації
            best = max((n for n, ok in passing.items() if any(ok.values())), default=0)
            upper = min((n for n in passing if n > best), default=None)
            if upper and upper - best > 1:
                calibrate((best + upper) // 2)
            if not best and not any(any(v.values()) for v in passing.values()):
                calibrate(1)
        rate = self.args.main_rate or max((n for n, ok in passing.items() if any(ok.values())), default=1)
        self.data['calibration_passing'] = {str(k): v for k, v in passing.items()}
        self.data['main_rate'] = rate
        self.checkpoint()
        print(f'Основне порівняння: {rate} оп/с, {self.args.repeats} повтори × 2 конфігурації × 2 потоки.', flush=True)
        for repeat in range(1, self.args.repeats + 1):
            for mix in MIXES:
                order = tuple(TOPOLOGIES) if repeat % 2 else tuple(reversed(TOPOLOGIES))
                for topology in order:
                    self.window('main', topology, mix, rate, self.args.main_seconds, repeat)

    def window(self, phase, topology, mix, rate, seconds, repeat):
        label = f'{phase[0]}{rate:04}-{topology}-{mix}-{repeat}'
        print(f'{label}: {seconds} с', flush=True)
        created = self.probe('event', self.prefix, '--label', label, '--tasks', self.args.tasks)
        event = created['event']
        readiness = self.probe('ready', event, '--nodes', 'A,B', '--timeout', 60)
        data_path = self.push('p2-event', created)
        cpus = self.set_cpus(topology)
        key_prefix = f'{self.prefix}-{label}'
        targets = ','.join(f'http://{svc}:8000' for svc in TOPOLOGIES[topology])
        env = {'P2_RATE': rate, 'P2_SECONDS': seconds, 'P2_TARGETS': targets, 'P2_MIX': mix, 'P2_PREFIX': key_prefix,
               'P2_SESSIONS': self.sessions, 'P2_DATA': data_path, 'P2_CORRECT_EVERY': self.args.correct_every,
               'P2_RETRY_EVERY': self.args.retry_every}
        cmd = ['docker', 'exec']
        for k, v in env.items():
            cmd.extend(['-e', f'{k}={v}'])
        cmd += [self.ids['k6'], 'k6', 'run', '--quiet', '--log-format', 'raw', '--log-output', 'stdout', '/load/p2.js']
        before = self.pg_stat()
        monitor = Monitor(self.ids['postgres'], event, f'/tmp/p2-stop-{label}',
                          seconds + self.args.drain_timeout + 90)
        metrics = first = None
        try:
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ROOT, encoding='utf-8',
                                  errors='replace') as proc, (self.out / (label + '.log')).open('w', encoding='utf-8') as log:
                for line in proc.stdout:
                    log.write(line)
                    log.flush()
                    if 'P2_FIRST=' in line:
                        first = int(line.strip().split('P2_FIRST=', 1)[1]) / 1000
                    if line.startswith('P2_SUMMARY='):
                        metrics = json.loads(line[len('P2_SUMMARY='):])
                if proc.wait() or metrics is None or first is None:
                    raise RuntimeError(f'Неповний вихід k6: {label}.log')
            ended = time.time()
            drain_s = monitor.wait_drained(ended, self.args.drain_timeout)
        finally:
            monitor.stop()
        time.sleep(1.05)  # статистика backend у pg_stat_database оновлюється із затримкою
        after = self.pg_stat()
        sql = {k: after[k] - before[k] for k in PG_STAT}
        wall = after['time'] - before['time']
        stored = self.probe('window', event, '--prefix', key_prefix)
        final = self.probe('finish', event, '--timeout', 120)

        def count(name):
            return int(metrics.get(name, {}).get('values', {}).get('count', 0))

        def trend(name):
            v = metrics.get(name, {}).get('values', {})
            return {'p50_ms': v.get('med'), 'p95_ms': v.get('p(95)'), 'max_ms': v.get('max'), 'count': v.get('count', 0)}

        starts, dropped = count('p2_started'), count('dropped_iterations')
        network, server, other = count('p2_network_errors'), count('p2_5xx'), count('p2_other_http')
        technical = network + server + other
        receipts = count('p2_receipts')
        receipt = trend('p2_receipt_ms')
        fresh = stored['freshness_s']
        checks = {
            'planned_started': starts >= rate * seconds - 1 and dropped == 0,
            'technical_errors_below_1pct': technical < 0.01 * max(starts, 1),
            'receipt_p95': receipt['p95_ms'] is not None and receipt['p95_ms'] <= self.args.receipt_p95_ms,
            'queue_drained': drain_s is not None,
            'receipts_match_db': receipts == stored['stored'],
            'retries_consistent': count('p2_retry_mismatch') == 0,
            'reconciled': not final['differences'],
            'freshness_p95': fresh['p95'] is None or fresh['p95'] <= 5,
        }
        row = {'phase': phase, 'repeat': repeat, 'topology': topology, 'mix': mix, 'event': event,
               'target_rate': rate, 'seconds': seconds, 'cpus': cpus, 'readiness': readiness,
               'starts': starts, 'started_rps': starts / seconds, 'dropped_iterations': dropped,
               'submissions_started': count('p2_submit_started'), 'receipts': receipts,
               'receipts_rps': receipts / seconds, 'retry_ok': count('p2_retry_ok'),
               'retry_mismatch': count('p2_retry_mismatch'), 'leaderboard_ok': count('p2_board_ok'),
               'catalog_ok': count('p2_catalog_ok'), 'network_errors': network, 'http_5xx': server,
               'other_http_errors': other, 'nodes': {'A': count('p2_node_A'), 'B': count('p2_node_B')},
               'receipt': receipt, 'retry': trend('p2_retry_ms'), 'leaderboard': trend('p2_board_ms'),
               'catalog': trend('p2_catalog_ms'), 'drain_seconds': drain_s, 'queue': monitor.summary(first, ended),
               'db_window': stored, 'db_counter_delta': sql, 'db_counter_interval_s': wall,
               'db_tx_s': (sql['xact_commit'] + sql['xact_rollback']) / wall, 'reconcile': final,
               'resources': self.stats.summary(first, first + seconds), 'checks': checks,
               'passed': all(checks.values()), 'raw_k6': label + '.log'}
        self.data['windows'].append(row)
        self.checkpoint()
        verdict = 'так' if row['passed'] else 'ні: ' + ', '.join(k for k, ok in checks.items() if not ok)
        print(f'  квитанція p95 {receipt["p95_ms"] or 0:.1f} мс, черга max {row["queue"]["max_pending"]}, '
              f'осушення {drain_s if drain_s is None else round(drain_s, 1)} с, пройшло: {verdict}', flush=True)
        return row


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project', default=os.getenv('COMPOSE_PROJECT_NAME'), required=not os.getenv('COMPOSE_PROJECT_NAME'),
                   help='Ім’я Compose-проєкту з піднятим профілем integrated')
    p.add_argument('--cpu-budget', type=float, default=2.0, help='Сумарний CPU вузлів API, що отримують потік')
    p.add_argument('--participants', type=int, default=200)
    p.add_argument('--tasks', type=int, default=10)
    p.add_argument('--correct-every', type=int, default=5, help='≈ 1/N нових подань — правильний прапор')
    p.add_argument('--retry-every', type=int, default=20, help='≈ 1/N подань — контрольний повтор ключа')
    p.add_argument('--receipt-p95-ms', type=float, default=500, help='Робочий SLO §12: p95 до квитанції')
    p.add_argument('--drain-timeout', type=float, default=120, help='Скільки чекати осушення черги після вікна, с')
    p.add_argument('--calibration-seconds', type=int, default=10)
    p.add_argument('--main-seconds', type=int, default=60)
    p.add_argument('--repeats', type=int, default=3)
    p.add_argument('--main-rate', type=int, help='Задати основну сходинку (оп/с) і пропустити калібрування')
    p.add_argument('--disk', help='Опис диска, на якому Docker зберігає том PostgreSQL')
    p.add_argument('--out', type=Path, default=LOAD / 'results')
    a = p.parse_args()
    if (a.cpu_budget <= 0 or a.participants < 1 or a.tasks < 2 or a.correct_every < 1 or a.retry_every < 2
            or a.receipt_p95_ms <= 0 or a.repeats < 1 or (a.main_rate is not None and a.main_rate < 1)):
        p.error('Потрібні додатні параметри; --tasks ≥ 2 (гаряче завдання + решта), --retry-every ≥ 2')
    Run(a).start()
