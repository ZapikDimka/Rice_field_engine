"""Метадані стенда та вибірки Docker, без сторонніх бібліотек на хості."""
import hashlib
import json
import os
import platform
import subprocess
import re
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def command(args, *, input=None, timeout=60):
    result = subprocess.run(args, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT,
                            encoding='utf-8', errors='replace', timeout=timeout)
    if result.returncode:
        # stdout пробника / inspect і stderr клієнта можуть містити токени, підписи та паролі.
        raise RuntimeError(f'{args[0]}: код завершення {result.returncode}')
    return result.stdout.strip()


def optional(args):
    try:
        return command(args)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
        return f'Недоступно: {e}'


def environment(ids, disk):
    info = json.loads(command(['docker','info','--format','{{json .}}']))
    hw = {'os': platform.platform(), 'logical_cpu': os.cpu_count(), 'cpu_model': platform.processor()}
    if os.name == 'nt':
        text = optional(['powershell','-NoProfile','-Command',
                         "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                         '@{cpu=(Get-CimInstance Win32_Processor)[0].Name; '
                         'ram=(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory; '
                         'disks=@(Get-PhysicalDisk | Select-Object FriendlyName,MediaType,BusType)} | ConvertTo-Json -Depth 4 -Compress'])
        try:
            data = json.loads(text)
            hw.update(cpu_model=data['cpu'], ram_bytes=int(data['ram']), disks=data['disks'])
        except (ValueError, KeyError, TypeError):
            hw['inventory_error'] = text
    else:
        if Path('/proc/cpuinfo').exists():
            hw['cpu_model'] = next((s.split(':',1)[1].strip() for s in Path('/proc/cpuinfo').read_text().splitlines()
                                    if s.startswith('model name')), hw['cpu_model'])
        if hasattr(os, 'sysconf'):
            hw['ram_bytes'] = os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')
        hw['disks'] = optional(['lsblk','-d','-o','NAME,ROTA,MODEL,TYPE,SIZE'])
    hw['storage_note'] = disk
    fingerprint = hashlib.sha256()
    sources = [ROOT/'Dockerfile', ROOT/'requirements.txt', ROOT/'compose.yaml']
    for name in ('competition_engine','db/migrations','load','tests/profile','examples','contracts'):
        sources.extend(p for p in (ROOT/name).rglob('*') if p.is_file() and 'results' not in p.parts
                       and '__pycache__' not in p.parts and p.suffix in {'.py','.sql','.js','.html','.json','.yaml'})
    for p in sorted(sources):
        fingerprint.update(p.relative_to(ROOT).as_posix().encode() + b'\0' + hashlib.sha256(p.read_bytes()).digest())
    # Білі списки: конфігурація Compose та docker inspect містять паролі в Env.
    raw = json.loads(command(['docker','inspect',*ids.values()]))
    containers = {}
    for (svc, _), obj in zip(ids.items(), raw):
        limits = obj['HostConfig']
        containers[svc] = {'image': obj['Config']['Image'], 'image_id': obj['Image'],
                           'networks': list(obj['NetworkSettings']['Networks']),
                           'limits': {k: limits.get(k) for k in ('NanoCpus','CpuQuota','CpuPeriod','CpusetCpus','Memory','MemorySwap','NetworkMode')}}
    return {'host': hw, 'engine': {k: info.get(k) for k in ('ServerVersion','OSType','OperatingSystem','Architecture','NCPU','MemTotal','Driver')},
            'containers': containers, 'compose_version': command(['docker','compose','version','--short']),
            'git_commit': optional(['git','rev-parse','--verify','HEAD']),
            'git_status': optional(['git','status','--short','--untracked-files=normal']), 'source_sha256': fingerprint.hexdigest()}


class Stats:
    def __init__(self, ids, out):
        self.ids = {cid[:12]: svc for svc, cid in ids.items()}
        self.out = out
        self.rows = []
        self.errors = []

    def __enter__(self):
        self.proc = subprocess.Popen(['docker','stats','--format','{{json .}}',*self.ids], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, encoding='utf-8', errors='replace', cwd=ROOT)
        self.thread = threading.Thread(target=self._stream, daemon=True)
        self.thread.start()
        return self

    def _stream(self):
        with self.out.open('w', encoding='utf-8') as f:
            for line in self.proc.stdout:
                # Windows CLI обгортає кожен JSON у CSI, а також друкує порожні рядки стирання екрана.
                line = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', line).strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    svc = self.ids[item['ID'][:12]]
                    if item['CPUPerc'] == '--':
                        continue  # Зупинений контейнер не має виміру CPU; це не 0% CPU.
                    cpu = float(item['CPUPerc'].rstrip('%'))
                except (ValueError, KeyError):
                    self.errors.append(line)
                    continue
                row = {'time': time.time(), 'service': svc, 'cpu_percent': cpu, 'memory': item['MemUsage'],
                       'net_io': item['NetIO'], 'block_io': item['BlockIO']}
                self.rows.append(row)
                f.write(json.dumps(row)+'\n')
                f.flush()

    def summary(self, start, end):
        result = {}
        for svc in self.ids.values():
            cpu = [r['cpu_percent'] for r in self.rows if r['service'] == svc and start <= r['time'] <= end]
            result[svc] = {'samples': len(cpu), 'mean_cpu_percent': sum(cpu)/len(cpu) if cpu else None,
                           'max_cpu_percent': max(cpu) if cpu else None}
        return result

    def __exit__(self, *_):
        self.proc.terminate()
        self.proc.wait(timeout=10)
        self.thread.join(timeout=2)
        self.proc.stdout.close()
