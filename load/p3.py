"""python load/p3.py --project rice-p3 — з кореня репозиторію."""
import argparse
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from report import render
from telemetry import ROOT, Stats, command, environment

LOAD = Path(__file__).resolve().parent
HIT = 'competition_snapshot_cache_hits_total'
MISS = 'competition_snapshot_cache_misses_total'
MODES = ('postgres', 'redis')


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')


class Run:
    def __init__(self, args):
        self.args = args
        self.run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid4().hex[:6]
        self.out = args.out / self.run_id
        self.out.mkdir(parents=True, exist_ok=False)
        self.compose = ['docker','compose','-p',args.project,'--profile',args.profile,'--profile','load']
        self.event = args.event or ('P3-'+self.run_id)
        self.integrated = args.event is not None
        self.data = {'run_id': self.run_id, 'project': args.project, 'profile': args.profile,
                     'evidence': 'інтегрований' if self.integrated else 'автономний', 'event': self.event,
                     'thresholds': {'read_p95_ms': args.read_p95_ms, 'technical_error_fraction_exclusive': 0.01,
                                    'dropped_iterations_max': 0, 'freshness_p95_seconds': 5},
                     'p95_receipt_ms': None, 'drain_seconds': None, 'windows': []}
        self.probe_script = (LOAD/'probe.py').read_text(encoding='utf-8')

    def probe(self, action, *args):
        return json.loads(command(['docker','exec','-i',self.ids['api-a'],'python','-',action,self.event,*map(str,args)],
                                  input=self.probe_script, timeout=90))

    def checkpoint(self):
        save(self.out/'summary.json', self.data)

    def start(self):
        print(f'P3 {self.run_id}: {self.out}', flush=True)
        self.ids = {}
        services = ('api-a','api-db','postgres','redis','publisher') + (('worker',) if self.integrated else ())
        for svc in services:
            cid = command([*self.compose,'ps','--status','running','-q',svc])
            if not re.fullmatch('[0-9a-f]{12,64}', cid):
                raise RuntimeError(f'Потрібен один запущений {svc} у проекті {self.args.project}')
            self.ids[svc] = cid
        cid = command([*self.compose,'run','-d','--no-deps','--entrypoint','sh','k6','-c','exec sleep 3600'], timeout=180)
        self.ids['k6'] = cid.splitlines()[-1]
        try:
            self.data['environment'] = environment(self.ids, self.args.disk)
            self.data['generator'] = {'placement': 'контейнер у мережі Compose на тому самому Docker Engine',
                                      'k6_version': command(['docker','exec',self.ids['k6'],'k6','version'])}
            self.checkpoint()
            with Stats(self.ids, self.out/'resources.jsonl') as self.stats:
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
            # Видаляємо лише власний одноразовий k6 за ID. Не зачіпаємо стенд чи томи.
            command(['docker','rm','-f',self.ids['k6']])

    def measure(self):
        if not self.integrated:
            self.data['dataset'] = self.probe('seed')
        else:
            self.data['dataset'] = {'seed': self.args.dataset_seed, 'source': 'дані реального каталогу й worker',
                                    'integration_schema': self.probe('integration')}
        self.data['builds'] = [self.probe('build') for _ in range(3)]
        self.version = self.data['builds'][-1]['version']
        self.pinned = self.probe('profile', '--version', self.version)
        self.data['probe_snapshot'] = self.pinned
        self.checkpoint()
        print('Окреме вікно свіжості (сталий потік 10 GET/с).', flush=True)
        if self.integrated:
            print('Зараз подайте нові правильні відповіді в інтегровану тестову подію.', flush=True)
        self.window('freshness', 'redis', 10, 32 if self.integrated else 18, 0)
        if not self.integrated:
            self.version = self.probe('seal')['version']
        self.pinned = self.probe('profile', '--version', self.version)
        self.data['snapshot'] = self.pinned
        self.checkpoint()
        passing = {}

        def calibrate(rate):
            rows = [self.window('calibration', mode, rate, 5, 0) for mode in MODES]
            passing[rate] = all(r['passed_read'] for r in rows)

        for rate in (10,50,100,250):
            calibrate(rate)
        best = max((n for n, ok in passing.items() if ok), default=0)
        if self.args.main_rate is None:
            upper = min((n for n in passing if n > best), default=None)
            if upper:
                calibrate((best+upper)//2)
            if not any(passing.values()):
                calibrate(1)
        rate = self.args.main_rate or max((n for n, ok in passing.items() if ok), default=1)
        self.data['main_rate'] = rate
        self.checkpoint()
        for repeat in range(1,4):
            for mode in MODES if repeat % 2 else reversed(MODES):
                self.window('main', mode, rate, 60, repeat)

    def window(self, phase, mode, rate, seconds, repeat):
        label = f'{phase}-{rate}-{repeat}-{mode}'
        print(f'{label}: {seconds} с', flush=True)
        before = self.probe('begin','--version',self.version,'--pages',self.pinned['pages'])
        env = {'P3_RATE': rate, 'P3_SECONDS': seconds, 'P3_URL': 'http://'+('api-a' if mode=='redis' else 'api-db')+':8000',
               'P3_EVENT': self.event, 'P3_VERSION': self.version, 'P3_PAGES': self.pinned['pages'], 'P3_NOTIFY': 1}
        cmd = ['docker','exec']
        for k,v in env.items():
            cmd.extend(['-e',f'{k}={v}'])
        cmd += [self.ids['k6'],'k6','run','--quiet','--log-format','raw','--log-output','stdout','/load/p3.js']
        metrics = None
        first = None
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ROOT,
                              encoding='utf-8', errors='replace') as proc, (self.out/(label+'.log')).open('w',encoding='utf-8') as log:
            for line in proc.stdout:
                log.write(line)
                log.flush()
                if 'P3_FIRST=' in line:
                    first = int(line.strip().split('P3_FIRST=',1)[1])/1000
                    if phase=='freshness':
                        probe_start = time.time()
                        lag = self.probe('freshness', *(['--integrated'] if self.integrated else []))
                        self.data['freshness'] = {'samples': lag, 'probe_start': probe_start, 'probe_end': time.time()}
                if line.startswith('P3_SUMMARY='):
                    metrics = json.loads(line[len('P3_SUMMARY='):])
            if proc.wait() or metrics is None or first is None:
                raise RuntimeError(f'Неповний вихід k6: {label}.log')
        # PG 14+ публікує статистику backend із затримкою; час між знімками зберігається окремо.
        time.sleep(1.05)
        after = self.probe('sample')
        sql = {k:v-before['postgres'][k] for k,v in after['postgres'].items()}
        delta = {name: {k:v-before['paths'][name][k] for k,v in counters.items()} for name,counters in after['paths'].items()}

        def count(name):
            return int(metrics.get(name,{}).get('values',{}).get('count',0))
        starts, completed, ok = count('p3_started'), count('http_reqs'), count('p3_ok')
        dropped, network, server, other = map(count, ('dropped_iterations','p3_network_errors','p3_5xx','p3_other_http'))
        all_errors = network + server + other
        p = metrics['http_req_duration']['values']
        wall = after['time'] - before['time']
        route_ok = delta[mode][HIT if mode=='redis' else MISS] == ok and delta[mode][MISS if mode=='redis' else HIT] == 0
        passed = (completed == starts == ok + all_errors and starts >= rate * seconds - 1 and dropped == 0 and
                  all_errors < 0.01 * starts and p['p(95)'] <= self.args.read_p95_ms and route_ok)
        stats = self.stats.summary(first, first+seconds)
        if phase=='main' and any(not value['samples'] for value in stats.values()):
            raise RuntimeError(f'Немає вибірок CPU {label}: {self.stats.errors[-3:]}')
        row = {'phase': phase, 'repeat': repeat, 'mode': mode, 'version': self.version, 'target_rate': rate, 'seconds': seconds,
               'starts': starts, 'completed': completed, 'successes': ok, 'started_rps': starts/seconds, 'achieved_rps': ok/seconds,
               'p50_ms': p['med'], 'p95_ms': p['p(95)'], 'dropped_iterations': dropped, 'network_errors': network,
               'http_5xx': server,'other_http_errors': other, 'db_counter_delta': sql, 'db_counter_interval_s': wall,
               'db_tx_s': (sql['xact_commit']+sql['xact_rollback'])/wall, 'api_counter_delta': delta,
               'route_proven': route_ok, 'resources': stats, 'passed_read': passed, 'raw_k6': label+'.log'}
        if phase=='freshness':
            # Тут додаткові GET від спостерігача: дельта hits не є чистим виміром k6.
            row['route_proven'] = row['passed_read'] = None
            row['probe_during_load'] = self.data['freshness']['probe_end'] <= first + seconds
            if not row['probe_during_load']:
                raise RuntimeError('Спостереження завершилось після вікна сталого потоку')
        self.data['windows'].append(row)
        self.checkpoint()
        return row


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project', default=os.getenv('COMPOSE_PROJECT_NAME'), required=not os.getenv('COMPOSE_PROJECT_NAME'), help='Ім’я окремого Compose-проєкту')
    p.add_argument('--profile', default='scoring', help='Профіль наявного стенда')
    p.add_argument('--event', help='Інтегрований режим: активна тестова подія справжнього каталогу, без автономного seed')
    p.add_argument('--dataset-seed', help='Ідентифікатор версії/seed інтегрованого набору')
    p.add_argument('--disk', help='Опис диска, на якому Docker зберігає том PostgreSQL')
    p.add_argument('--read-p95-ms', type=float, default=200, help='Локальна ціль читання, не SLO квитанції')
    p.add_argument('--main-rate', type=int, help='Задати основну сходинку замість автовибору за калібруванням')
    p.add_argument('--out', type=Path, default=LOAD/'results')
    a = p.parse_args()
    if a.read_p95_ms <= 0 or (a.main_rate is not None and a.main_rate < 1) or (a.event and not a.dataset_seed):
        p.error('Потрібні додатні пороги/інтенсивність і --dataset-seed для --event')
    Run(a).start()
