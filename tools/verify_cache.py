"""T10: зупинити тільки Redis явно обраного тестового Compose-проєкту; повернути його у finally."""
import argparse
import json
import subprocess
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]


def verify(project: str, event: str):
    if not project.startswith('rice-'):
        raise ValueError('Потрібна явна назва тестового проєкту rice-*')
    compose = ['docker', 'compose', '-p', project, '--profile', 'scoring']
    def command(*args):
        return subprocess.check_output([*compose, *args], cwd=ROOT, encoding='utf-8').strip()
    bind = command('port', 'api-a', '8000')
    if not bind.startswith('127.0.0.1:'):
        raise RuntimeError('Очікується автономний API на loopback')
    def get(path):
        with urlopen('http://' + bind + path, timeout=10) as response:
            return json.load(response)
    board = '/events/' + quote(event, safe='') + '/leaderboard'
    initial = get(board)
    board += f'?page=1&version={initial["version"]}'
    if get(board) != initial:
        raise AssertionError('Початкова версія не відтворюється')
    hit = 'competition_snapshot_cache_hits_total'
    miss = 'competition_snapshot_cache_misses_total'
    before = get('/metrics')
    try:
        command('stop', 'redis')
        offline = get(board)
        down = get('/metrics')
        if offline != initial or down[miss] <= before[miss]:
            raise AssertionError('Знімок PostgreSQL не відтворено під час відмови Redis')
    finally:
        command('up', '-d', '--wait', '--no-deps', 'redis')
    # Новий Redis без персистентності: перше читання закріпленої сторінки відновлює її.
    if get(board) != initial:
        raise AssertionError('Втрачено закріплену версію після рестарту')
    recovered = get('/metrics')
    if recovered[miss] <= down[miss]:
        raise AssertionError('Очікувався промах кешу після старту порожнього Redis; візьміть завершену подію')
    if get(board) != initial or (after := get('/metrics'))[hit] <= recovered[hit]:
        raise AssertionError('Повторне читання не повернуло сторінку з Redis')
    return {'proof': 'standalone', 'event_id': event, 'version': initial['version'],
            'before': before, 'offline': down, 'refilled': recovered, 'next_read': after,
            'same_page': True}


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project', required=True)
    p.add_argument('--event', required=True)
    args = p.parse_args()
    print(json.dumps(verify(args.project, args.event), indent=2))
