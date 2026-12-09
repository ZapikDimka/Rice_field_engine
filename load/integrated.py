"""Один локальний дослід: python load/integrated.py (Docker Desktop, Python 3.12+)."""
import argparse
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from telemetry import ROOT, Stats, command, environment
from integrated_report import render

COMPOSE_FILE = 'compose.integrated.yaml'
SERVICES = ('gateway', 'api-a', 'api-b', 'worker', 'publisher', 'postgres', 'redis', 'files')


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def free_subnet():
    ids = command(['docker', 'network', 'ls', '-q']).split()
    pools = command(['docker', 'network', 'inspect', '--format', '{{json .IPAM.Config}}', *ids])
    allocated = [ipaddress.ip_network(c['Subnet'], strict=False) for line in pools.splitlines()
                 for c in json.loads(line) or [] if c.get('Subnet')]
    return next(str(candidate) for candidate in ipaddress.ip_network('10.254.0.0/16').subnets(new_prefix=24)
                if not any(n.version == 4 and candidate.overlaps(n) for n in allocated))


def private_env(path):
    with socket.socket() as api, socket.socket() as files:
        api.bind(('127.0.0.1', 0))
        files.bind(('127.0.0.1', 0))
        values = {'INTEGRATED_PORT': api.getsockname()[1], 'INTEGRATED_FILES_PORT': files.getsockname()[1],
                  'INTEGRATED_SUBNET': free_subnet(), 'INTEGRATED_FILES_URL': 'http://files:9000'}
    for key in ('INTEGRATED_DB_PASSWORD', 'INTEGRATED_S3_SECRET', 'SESSION_SECRET', 'REQUEST_HMAC_KEY',
                'FLAG_HMAC_KEY', 'DEMO_PASSWORD'):
        values[key] = secrets.token_hex(24)
    with open(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w', encoding='ascii') as f:
        for key, value in values.items():
            f.write(f'{key}={value}\n')
    return {k: str(v) for k,v in values.items()}


class Experiment:
    def __init__(self, args):
        self.args = args
        self.name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:8]
        self.project = 'rice-mixed-' + self.name.lower()
        self.out = ROOT/'load'/'results'/self.name
        self.out.mkdir(parents=True)
        self.private = ROOT/'.runtime'/self.name
        self.private.mkdir(parents=True)
        path = self.private/'compose.env'
        values = private_env(path)
        # Compose: host env переважає --env-file. Не успадковуємо чужі порти, пароль чи S3-адресу.
        self.env = {**os.environ, **values, 'COMPOSE_PROJECT_NAME': self.project}
        self.compose = ['docker','compose','--env-file',str(path),'-p',self.project,'-f',COMPOSE_FILE,
                        '--profile','integrated','--profile','load']
        self.offsets = {'worker': max(12, args.seconds-58), 'api-b': max(34, args.seconds-36)}
        self.report = {'run_id':self.name,'project':self.project,'profile':'integrated', 'rate':args.rate,
                       'seconds':args.seconds,'participants':args.users,'burst_users':args.burst,
                       'fault_mode':args.faults,'faults':{},'passed':False}
        self.ids = {}
        self.disposable = []
        self.samples = []
        self.stop = threading.Event()

    def compose_run(self, *args, quiet=False, timeout=180):
        result = subprocess.run([*self.compose, *args], cwd=ROOT, env=self.env, text=True,
                                encoding='utf-8', errors='replace', stdout=subprocess.PIPE if quiet else None,
                                timeout=timeout, check=True)
        return (result.stdout or '').strip()

    def probe(self, action, *args, data=None, timeout=180):
        cmd = ['docker','exec','-i','-e',f'LOAD_RUN_ID={self.name}',self.ids['observer'],
               'python','-m','load.integrated_probe',action,*map(str,args)]
        # Seed повертає дійсні секрети сесій. Не журналювати stdout/stderr довільної команди.
        proc = subprocess.run(cmd,input=data,capture_output=True,text=True,encoding='utf-8',timeout=timeout)
        if not proc.stdout.strip():
            raise RuntimeError(f'Проба {action} не повернула JSON (код {proc.returncode})')
        result = json.loads(proc.stdout)
        if proc.returncode and not (action == 'verify' and 'differences' in result):
            raise RuntimeError(result.get('error', f'Проба {action}: код {proc.returncode}'))
        return result

    def boot(self):
        self.compose_run('build','migrate',timeout=300)
        self.compose_run('up','-d','--wait','gateway','worker','publisher',timeout=180)
        for svc in SERVICES:
            self.ids[svc] = self.compose_run('ps','-q',svc,quiet=True)
        for svc, image, entry in [('observer','migrate','sleep'),('k6','k6','sleep')]:
            cid = self.compose_run('run','-d','--no-deps','--entrypoint',entry,image,'1800',quiet=True)
            self.ids[svc] = cid.splitlines()[-1]
            self.disposable.append(self.ids[svc])
        if not all(re.fullmatch(r'[a-f0-9]{12,64}',v) for v in self.ids.values()):
            raise RuntimeError('Не знайдено окремих контейнерів досліду')
        meta = environment(self.ids, None)
        meta['integrated_compose_sha256'] = hashlib.sha256((ROOT/COMPOSE_FILE).read_bytes()).hexdigest()
        meta['nginx_sha256'] = hashlib.sha256((ROOT/'nginx.integrated.conf').read_bytes()).hexdigest()
        meta['k6_version'] = command(['docker','exec',self.ids['k6'],'k6','version'])
        self.report['environment'] = meta

    def fault(self, service, first):
        target = first + self.offsets[service]
        if self.stop.wait(max(0, target-time.time())):
            return
        record = self.report['faults'][service] = {'stop_requested':time.time()}
        cid = self.ids[service]
        try:
            command(['docker','stop','-t','12',cid],timeout=20)
            record['stopped'] = time.time()
            if command(['docker','inspect','--format','{{.State.Status}}',cid]) != 'exited':
                raise RuntimeError(f'Контейнер {service} не зупинився')
            if service == 'api-b':
                # Доводимо доступність саме через gateway, а не прямим зверненням до api-a.
                code = ('import httpx; r=httpx.get("http://gateway/health/live",timeout=6); '
                        'r.raise_for_status(); print(r.headers["x-ingress-id"])')
                record['surviving_ingress'] = command(['docker','exec',self.ids['observer'],'python','-c',code])
            self.stop.wait(max(0, target+8-time.time()))
        finally:
            record['restart_requested'] = time.time()
            command(['docker','start',cid])
            if service == 'api-b':
                deadline = time.monotonic() + 35
                while command(['docker','inspect','--format','{{.State.Health.Status}}',cid]) != 'healthy':
                    if time.monotonic() >= deadline:
                        raise RuntimeError('API B не повернувся у healthy')
                    time.sleep(0.25)
            record['restarted'] = time.time()

    def monitor(self, event_id):
        cmd = ['docker','exec',self.ids['observer'],'python','-u','-m','load.integrated_probe','watch',event_id]
        with subprocess.Popen(cmd,stdout=subprocess.PIPE,text=True,encoding='utf-8') as proc, \
                (self.out/'queue.jsonl').open('w',encoding='utf-8') as f:
            try:
                for line in proc.stdout:
                    row = json.loads(line)
                    if 'state' not in row:
                        raise RuntimeError(row.get('error', 'Неповна відповідь монітора БД'))
                    self.samples.append(row)
                    f.write(line); f.flush()
                    if self.stop.is_set() or row['state']=='finished':
                        return
                raise RuntimeError('Монітор БД зупинився до фіналізації')
            finally:
                if proc.poll() is None:
                    proc.terminate()

    def measure(self, fixture):
        eid = fixture['event_id']
        command(['docker','exec','-i',self.ids['k6'],'sh','-c','umask 077; cat > /tmp/contest.json'],
                input=json.dumps(fixture))
        # Зберігаємо лише публічні параметри, а не сесії чи еталони правильних відповідей.
        self.report['event'] = {k:fixture[k] for k in ('event_id','start_at','end_at')}
        self.report['files'] = [{k:v for k,v in a.items() if k in ('size_bytes','sha256')} for a in fixture['attachments']]
        end = datetime.fromisoformat(fixture['end_at']).timestamp()
        start = datetime.fromisoformat(fixture['start_at']).timestamp()
        time.sleep(max(0,start-time.time()))
        args=self.args
        k6=['docker','exec']
        for k,v in {'MIX_RATE':args.rate,'MIX_SECONDS':args.seconds,'BURST_USERS':args.burst,'FAULTS':args.faults,
                    'WORKER_AT':self.offsets['worker'],'API_AT':self.offsets['api-b']}.items():
            k6 += ['-e', f'{k}={v}']
        k6 += [self.ids['k6'],'k6','run','--quiet','--log-format','raw','--log-output','stdout','/load/integrated.js']
        receipts, calls, first, metrics = set(), 0, None, None
        fresh = []
        with ThreadPoolExecutor(max_workers=3) as pool, Stats(self.ids,self.out/'resources.jsonl') as stats:
            sampler = pool.submit(self.monitor,eid)
            faults = []
            try:
                started = time.time()
                with subprocess.Popen(k6,stdout=subprocess.PIPE,stderr=subprocess.STDOUT, text=True,
                                      encoding='utf-8',errors='replace',cwd=ROOT) as proc:
                    for line in proc.stdout:
                        line=line.strip()
                        if line.startswith('FIRST=') and first is None:
                            first = int(line[6:])/1000
                            for svc, mode in [('worker','worker'),('api-b','api')]:
                                if args.faults in ('both',mode):
                                    faults.append(pool.submit(self.fault,svc,first))
                        elif line.startswith('ACK='):
                            rid=line[4:]
                            if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',rid):
                                raise ValueError('Некоректний ID квитанції від генератора')
                            calls+=1; receipts.add(rid)
                        elif line.startswith('FRESH='):
                            received, visible = map(int, line[6:].split(','))
                            fresh.append({'received_ms':received, 'visible_ms':visible})
                        elif line.startswith('SUMMARY='):
                            metrics=json.loads(line[len('SUMMARY='):])
                    code=proc.wait()
                finished = time.time()
                self.report.update(k6_exit=code, ack_responses=calls, unique_acks=len(receipts),
                                   workload_start=started,mix_start=first,workload_end=finished)
                dump(self.out/'receipts.json',sorted(receipts))
                self.report['freshness_observations'] = fresh
                if metrics is None or first is None:
                    print('Діагностика: не отримано маркери від /load/integrated.js; конфіденційний вивід k6 не записувався.',file=sys.stderr)
                    raise RuntimeError(f'Немає повного результату k6 (код {code}, FIRST={first is not None}, SUMMARY={metrics is not None})')
                dump(self.out/'k6-summary.json',metrics)
                for future in faults:
                    future.result()
                if sampler.done(): sampler.result()
                while time.time() < end+65:
                    if sampler.done(): sampler.result()
                    if self.samples and self.samples[-1]['state']=='finished': break
                    time.sleep(0.5)
                if not self.samples or self.samples[-1]['state'] != 'finished':
                    raise RuntimeError('Після дедлайну подія не досягла finished: див. queue.jsonl')
                self.report['resources'] = stats.summary(started,finished)
                self.report['telemetry_errors'] = len(stats.errors)
                # У т.ч. при порушенні SLO: звіряємо факти, а не приховуємо проблемний прогін.
                self.report['verification'] = self.probe('verify',eid,data=json.dumps(sorted(receipts)))
            finally:
                self.stop.set()
                sampler.result()
        self.conclude(metrics)

    def conclude(self, metrics):
        if not self.samples: raise RuntimeError('Немає вимірів БД')
        rows=self.samples; faults=self.report['faults']; w=faults.get('worker'); api=faults.get('api-b')
        self.report['queue'] = {'max_pending':max(r['pending'] for r in rows),
                                'max_age_s':max(r['oldest_pending_s'] or 0 for r in rows),
                                'max_processing_error':max(r['processing_error'] for r in rows),
                                'last':rows[-1], 'samples':len(rows)}
        # Лічильники процесу api-b обнуляються після рестарту. Рахуємо дельти окремо
        # для двох вузлів, не прирівнюємо пропущену вибірку до нульових лічильників.
        self.report['cache_observed'] = totals = {}
        for node in ('A','B'):
            previous = None
            for sample in rows:
                counters = sample.get('cache',{}).get(node)
                if counters is None:
                    previous = None
                    continue
                for key,value in counters.items():
                    delta = value if previous is None or value < previous.get(key,0) else value-previous.get(key,0)
                    if previous is not None:
                        totals[key] = totals.get(key,0) + delta
                previous = counters
        first_pg, last_pg = rows[0]['postgres'], rows[-1]['postgres']
        self.report['pg_delta'] = {k:last_pg[k]-v for k,v in first_pg.items()
                                   if type(v) in (float,int) and type(last_pg.get(k)) in (float,int)}
        if w:
            w['max_pending_offline'] = max((r['pending'] for r in rows if w['stopped']<=r['time']<=w['restart_requested']),default=0)
            empty=next((r['time'] for r in rows if r['time']>=w['restart_requested'] and r['pending']==0),None)
            w['drain_observed_s']=None if empty is None else empty-w['restart_requested']
        self.report['k6_metrics'] = {k:v['values'] for k,v in metrics.items() if 'values' in v}
        self.report['passed'] = (self.report['k6_exit']==0 and self.report['unique_acks']>0 and
            self.report['verification']['ok'] and
            rows[-1]['state']=='finished' and rows[-1]['pending']==rows[-1]['processing_error']==0 and
            all(s['samples'] for s in self.report['resources'].values()) and not self.report['telemetry_errors'] and
            (not w or (w['max_pending_offline']>0 and w['drain_observed_s'] is not None)) and
            (not api or api.get('surviving_ingress')=='A'))
        if self.report['faults']:
            self.report['k6_guard_respected'] = all(f['restarted'] <= self.report['mix_start']+self.offsets[s]+13
                                                     for s,f in faults.items())
            self.report['passed'] &= self.report['k6_guard_respected']

    def run(self):
        print(f'Спільний стенд: {self.project}; результати: {self.out}', flush=True)
        try:
            self.boot()
            fixture=self.probe('seed', self.name,self.args.users,self.args.seconds+45,timeout=300)
            print(f'Згенеровано подію {fixture["event_id"]}; початок {fixture["start_at"]}',flush=True)
            self.measure(fixture)
        except Exception as exc:
            self.report['error']=f'{type(exc).__name__}: {exc}'
            raise
        finally:
            dump(self.out/'summary.json',self.report)
            render(self.report, self.out)
            print(f'Звіт: {self.out / "report.md"}',flush=True)
            for cid in reversed(self.disposable):
                subprocess.run(['docker','rm','-f',cid],stdout=subprocess.DEVNULL)
            if not self.args.keep:
                self.compose_run('down','--volumes','--remove-orphans',timeout=90,quiet=True)
                (self.private/'compose.env').unlink()
                self.private.rmdir()
            else:
                print(f'Збережений тестовий стенд: {self.project}, параметри: {self.private / "compose.env"}')
        return self.report['passed']


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--rate',type=int,default=20,help='Ціль змішаних операцій/с, без допоміжних HTTP')
    p.add_argument('--seconds',type=int,default=120,help='Тривалість сталого потоку, секунди')
    p.add_argument('--users',type=int,default=80)
    p.add_argument('--burst',type=int,default=16,help='Одночасні учасники на старті')
    p.add_argument('--faults',choices=['both','worker','api','none'],default='both')
    p.add_argument('--keep',action='store_true',help='Зберегти лише власний стенд після діагностики')
    args=p.parse_args()
    if not (1<=args.rate<=250 and 60<=args.seconds<=180 and 16<=args.users<=500 and 2<=args.burst<=min(64,args.users)):
        p.error('Межі ноутбука: rate 1–250, seconds 60–180, users 16–500, burst 2–64 і не більше users')
    sys.exit(not Experiment(args).run())
