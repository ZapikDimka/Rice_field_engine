"""python load/p1.py --project rice-catalog-p1 — з кореня репозиторію, на запущеному профілі catalog."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from p1_report import render
from telemetry import ROOT, Stats, command, environment

LOAD = Path(__file__).resolve().parent
TARGETS = ('popular', 'distinct')
# Калібрування зупиняється на першій невдалій сходинці, тож верх сітки коштує час лише коли проходить.
LINK_LADDER = (10, 50, 100, 200, 400, 800)
DOWNLOAD_LADDER = {'1mb': (10, 50, 100, 200, 400, 800), '25mb': (2, 4, 8, 16, 32, 64)}


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


class Run:
    def __init__(self, args):
        self.args = args
        self.run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:6]
        self.out = args.out / self.run_id
        self.out.mkdir(parents=True, exist_ok=False)
        self.compose = ['docker', 'compose', '-f', 'compose.catalog.yaml', '-p', args.project,
                        '--profile', 'catalog', '--profile', 'load']
        self.event = 'P1-' + self.run_id
        self.data = {'run_id': self.run_id, 'project': args.project, 'profile': 'catalog', 'evidence': 'автономний',
                     'event': self.event, 'mode': 'links-only' if args.links_only else 'full',
                     'thresholds': {'link_p95_ms': args.link_p95_ms, 'ttfb_p95_ms': args.ttfb_p95_ms,
                                    'technical_error_fraction_exclusive': 0.01, 'dropped_iterations_max': 0,
                                    'size_mismatch_max': 0},
                     'main_seconds': args.main_seconds, 'windows': [],
                     'control_flags': 'не застосовно: у профілі catalog немає приймання (intake); '
                                      'паралельні контрольні прапори — у повторі на спільному стенді M3'}
        self.probe_script = (LOAD / 'p1_probe.py').read_text(encoding='utf-8')

    # --- службові виклики --------------------------------------------------------------------------
    def probe(self, action, *args, timeout=600):
        return json.loads(command(['docker', 'exec', '-i', self.ids['api-a'], 'python', '-', action, self.event,
                                   *map(str, args)], input=self.probe_script, timeout=timeout))

    def push(self, name, payload):
        """Секрети (токени сесій, підписані URL) — лише у /tmp контейнера k6, не на диску хоста."""
        command(['docker', 'exec', '-i', self.ids['k6'], 'sh', '-c', f'cat > /tmp/{name}.json'],
                input=json.dumps(payload))
        return f'/tmp/{name}.json'

    def checkpoint(self):
        save(self.out / 'summary.json', self.data)

    # --- хід досліду -------------------------------------------------------------------------------
    def start(self):
        print(f'P1 {self.run_id}: {self.out}', flush=True)
        self.ids = {}
        for svc in ('api-a', 'postgres', 'files'):
            cid = command([*self.compose, 'ps', '--status', 'running', '-q', svc])
            if not re.fullmatch('[0-9a-f]{12,64}', cid):
                raise RuntimeError(f'Потрібен один запущений {svc} у проєкті {self.args.project}')
            self.ids[svc] = cid
        cid = command([*self.compose, 'run', '-d', '--no-deps', '--entrypoint', 'sh', 'k6', '-c', 'exec sleep 7200'],
                      timeout=180)
        self.ids['k6'] = cid.splitlines()[-1]
        try:
            self.data['environment'] = environment(self.ids, self.args.disk)
            self.data['environment']['compose_catalog_sha256'] = hashlib.sha256(
                (ROOT / 'compose.catalog.yaml').read_bytes()).hexdigest()
            self.data['generator'] = {'placement': 'контейнер у мережі Compose на тому самому Docker Engine',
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
            command(['docker', 'rm', '-f', self.ids['k6']])

    def measure(self):
        print('Seed: учасники, файли 1 і 25 МБ, публікація.', flush=True)
        self.dataset = self.probe('seed', '--participants', self.args.participants, '--distinct', self.args.distinct,
                                  '--dataset-seed', self.args.dataset_seed)
        self.data['dataset'] = self.dataset
        self.attachments = json.dumps(self.dataset['attachments'])
        self.data['integrity'] = self.probe('verify', '--attachments', self.attachments)
        if not self.data['integrity']['all_match']:
            raise RuntimeError(f"Файли у сховищі не збігаються з БД: {self.data['integrity']}")
        sessions = self.probe('sessions')['sessions']
        files_1mb = self.dataset['attachments']['1mb']
        self.link_data = {
            'popular': self.push('link-popular', {'sessions': sessions, 'task_id': self.dataset['task_id'],
                                                  'targets': [files_1mb['popular']]}),
            'distinct': self.push('link-distinct', {'sessions': sessions, 'task_id': self.dataset['task_id'],
                                                    'targets': files_1mb['distinct']})}
        self.checkpoint()

        if self.args.links_only:
            rate = self.args.link_rate
            print(f'Повтор видачі посилань: 3+3 основні вікна при {rate} старт/с.', flush=True)
        else:
            print('1. Синхронний сплеск запитів на доступ: кожен учасник один раз.', flush=True)
            for repeat in range(1, 4):
                for target in TARGETS if repeat % 2 else reversed(TARGETS):
                    self.window('burst', 'link', target, None, 0, 0, repeat)

            print('2. Сталий потік посилань: основні повтори й калібрування, якщо швидкість не задано.', flush=True)
            rate = self.ladder('link', None, LINK_LADDER, self.args.link_rate)
        self.data['main_rate'] = {'link': rate}
        self.main('link', None, rate)
        if self.args.links_only:
            return

        for size in ('1mb', '25mb'):
            print(f'3. Передачі {size}: калібрування й основні повтори.', flush=True)
            rate = self.ladder('download', size, DOWNLOAD_LADDER[size], None)
            self.data['main_rate'][size] = rate
            self.main('download', size, rate)

    def ladder(self, kind, size, steps, forced):
        if forced:
            return forced
        passing = {}

        def calibrate(rate):
            rows = [self.window('calibration', kind, target, size, rate, 5, 0) for target in TARGETS]
            passing[rate] = all(r['passed'] for r in rows)

        for rate in steps:
            calibrate(rate)
            if not passing[rate]:
                break  # вищі сходинки після відмови не дають нової інформації
        best = max((n for n, ok in passing.items() if ok), default=0)
        upper = min((n for n, ok in passing.items() if not ok and n > best), default=None)
        if upper and best and upper - best > 1:
            calibrate((best + upper) // 2)
        if not any(passing.values()):
            calibrate(1)
        return max((n for n, ok in passing.items() if ok), default=1)

    def main(self, kind, size, rate):
        self.checkpoint()
        for repeat in range(1, 4):
            for target in TARGETS if repeat % 2 else reversed(TARGETS):
                self.window('main', kind, target, size, rate, self.args.main_seconds, repeat)

    def window(self, phase, kind, target, size, rate, seconds, repeat):
        executor = 'burst' if phase == 'burst' else 'rate'
        label = f'{phase}-{kind}-{size or "link"}-{target}-{rate}-{repeat}'
        print(f'{label}' + (f': {seconds} с' if seconds else ''), flush=True)
        if kind == 'link':
            data_file = self.link_data[target]
        else:  # свіжі підписи перед кожним вікном: TTL 300 с перевищує вікно
            data_file = self.push('download', self.probe('urls', '--size', size, '--mode', target,
                                                         '--attachments', self.attachments))
            time.sleep(2)  # CPU пробника в api-a не має потрапити у вибірки вікна
        expected = self.dataset['sizes'][size] if size else 0
        env = {'P1_KIND': kind, 'P1_EXEC': executor, 'P1_RATE': rate, 'P1_SECONDS': seconds, 'P1_DATA': data_file,
               'P1_SIZE': expected, 'P1_URL': 'http://api-a:8000'}
        cmd = ['docker', 'exec']
        for k, v in env.items():
            cmd.extend(['-e', f'{k}={v}'])
        cmd += [self.ids['k6'], 'k6', 'run', '--quiet', '--log-format', 'raw', '--log-output', 'stdout', '/load/p1.js']
        metrics = first = None
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ROOT, encoding='utf-8',
                              errors='replace') as proc, (self.out / (label + '.log')).open('w', encoding='utf-8') as log:
            for line in proc.stdout:
                # Попередження k6 при помилці GET можуть містити підписаний URL. Зберігаємо лише виміри.
                if line.startswith('P1_SUMMARY='):
                    metrics = json.loads(line[len('P1_SUMMARY='):])
                    log.write(line)
                elif line.startswith('P1_FIRST='):
                    first = int(line[len('P1_FIRST='):]) / 1000
                    log.write(line)
            code = proc.wait()
            if code or metrics is None or first is None:
                raise RuntimeError(f'Неповний вихід k6 (код {code}): {label}.log')

        def count(name):
            return int(metrics.get(name, {}).get('values', {}).get('count', 0))

        def trend(name, stat):
            return metrics.get(name, {}).get('values', {}).get(stat)

        starts, completed, ok = count('p1_started'), count('http_reqs'), count('p1_ok')
        dropped, network, server, other, short = map(count, ('dropped_iterations', 'p1_network_errors', 'p1_5xx',
                                                            'p1_other_http', 'p1_size_mismatch'))
        transferred = count('p1_bytes')
        errors = network + server + other + short
        wall = max(1e-3, (trend('p1_end_epoch_ms', 'max') - trend('p1_start_epoch_ms', 'min')) / 1000)
        spread = (trend('p1_start_epoch_ms', 'max') - trend('p1_start_epoch_ms', 'min')) / 1000
        duration_p95, ttfb_p95 = trend('http_req_duration', 'p(95)'), trend('http_req_waiting', 'p(95)')
        limit = self.args.link_p95_ms if kind == 'link' else self.args.ttfb_p95_ms
        measured = duration_p95 if kind == 'link' else ttfb_p95
        planned = self.dataset['participants'] if executor == 'burst' else rate * seconds
        passed = (completed == starts == ok + errors and starts >= planned - 1 and dropped == 0 and short == 0
                  and errors < 0.01 * starts and measured <= limit)
        row = {'phase': phase, 'kind': kind, 'executor': executor, 'target': target, 'size': size,
               'size_bytes': expected, 'repeat': repeat, 'target_rate': rate, 'seconds': seconds, 'planned': planned,
               'starts': starts, 'completed': completed, 'successes': ok,
               'started_rps': starts / (seconds or spread or wall), 'achieved_rps': ok / (seconds or wall),
               'p50_ms': trend('http_req_duration', 'med'), 'p95_ms': duration_p95, 'max_ms': trend('http_req_duration', 'max'),
               'ttfb_p50_ms': trend('http_req_waiting', 'med'), 'ttfb_p95_ms': ttfb_p95,
               'dropped_iterations': dropped, 'network_errors': network, 'http_5xx': server,
               'other_http_errors': other, 'size_mismatch': short, 'bytes': transferred,
               'wall_seconds': wall, 'start_spread_seconds': spread, 'mb_per_s': transferred / wall / 1e6,
               'resources': self.stats.summary(first, first + wall), 'passed': passed, 'raw_k6': label + '.log'}
        self.data['windows'].append(row)
        self.checkpoint()
        time.sleep(1)  # розділити вікна у вибірках Docker stats
        return row


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project', default=os.getenv('COMPOSE_PROJECT_NAME'), required=not os.getenv('COMPOSE_PROJECT_NAME'),
                   help='Ім’я окремого Compose-проєкту з профілем catalog')
    p.add_argument('--participants', type=int, default=500, help='Учасники зі сесіями = розмір синхронного сплеску')
    p.add_argument('--distinct', type=int, default=8, help='Кількість різних файлів кожного розміру')
    p.add_argument('--dataset-seed', default='p1-v1', help='Seed детермінованих байтів файлів')
    p.add_argument('--link-p95-ms', type=float, default=500, help='Локальна ціль p95 видачі посилання')
    p.add_argument('--ttfb-p95-ms', type=float, default=1000, help='Локальна ціль p95 до першого байта')
    p.add_argument('--links-only', action='store_true',
                   help='Лише 3+3 основні вікна видачі посилань; потрібна фіксована --link-rate')
    p.add_argument('--link-rate', type=int, help='Задати сходинку посилань замість калібрування')
    p.add_argument('--main-seconds', type=int, default=20, help='Тривалість кожного основного вікна')
    p.add_argument('--disk', help='Опис диска, на якому Docker зберігає томи')
    p.add_argument('--out', type=Path, default=LOAD / 'results')
    a = p.parse_args()
    if a.links_only and a.link_rate is None:
        p.error('Для --links-only задайте --link-rate N')
    if a.link_rate is not None and a.link_rate < 1:
        p.error('--link-rate має бути додатним цілим числом')
    if min(a.participants, a.distinct, a.main_seconds) < 1 or min(a.link_p95_ms, a.ttfb_p95_ms) <= 0:
        p.error('Потрібні додатні значення')
    Run(a).start()
