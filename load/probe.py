"""Виконується лише всередині api-a; stdout — один JSON для драйвера P3."""
import argparse
import hashlib
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode
from urllib.request import urlopen

from competition_engine.contracts.types import CheckedSubmission
from competition_engine.scoring.db import cache, connect
from competition_engine.scoring.ledger import ScoreLedger
from competition_engine.scoring.publisher import LeaderboardPublisher

URL = {'redis': 'http://api-a:8000', 'postgres': 'http://api-db:8000'}
SEED = 613
ROWS = 500
HITS = 'competition_snapshot_cache_hits_total'
MISSES = 'competition_snapshot_cache_misses_total'


def get(mode, path):
    with urlopen(URL[mode] + path, timeout=5) as response:
        return json.load(response)


def page(event, mode='redis', number=1, version=None):
    query = {'page': number}
    if version is not None:
        query['version'] = version
    return get(mode, f'/events/{quote(event, safe="")}/leaderboard?' + urlencode(query))


def fact(tx, event, n):
    # Однаковий набір і порядок результатів; імена ID ізольовані між запусками.
    at = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=n)
    attempt = CheckedSubmission(event_id=event, task_id=event + '-task', entry_id=f'{event}-{n:04}',
                                submission_id=f'{event}-s{n}', ingress_id='A', received_at=at, correct=True)
    tx.execute('''INSERT INTO submissions (submission_id,event_id,task_id,entry_id,received_at,ingress_id,
                  status,correct,checked_at) VALUES (%s,%s,%s,%s,%s,%s,'correct',true,clock_timestamp())''',
               (attempt.submission_id, event, attempt.task_id, attempt.entry_id, at, attempt.ingress_id))
    if not ScoreLedger().apply_checked(attempt, tx).new_solve:
        raise ValueError('Контрольний факт не створив нового розв’язання')
    return attempt.entry_id


def seed(event):
    if not event.startswith('P3-'):
        raise ValueError('Для автономного seed потрібна окрема подія P3-*')
    with connect() as tx:
        tx.execute("INSERT INTO events (event_id,end_at) VALUES (%s, now()+interval '1 hour')", (event,))
        tx.execute('''INSERT INTO entries (entry_id,event_id,display_name)
                      SELECT %s || '-' || lpad(i::text,4,'0'), %s, 'P3 ' || ((i*%s) %% 1009)::text
                      FROM generate_series(1,%s) i''', (event, event, SEED, ROWS))
        tx.execute('''INSERT INTO tasks (event_id,task_id,scoring_config) VALUES (%s,%s,
                      '{"first_points":120,"base_points":100,"decay":1,"floor":1}')''', (event, event+'-task'))
        fact(tx, event, 1)
    return {'seed': SEED, 'entries': ROWS}


def timed_build(event):
    with connect() as tx:
        if tx.execute('SELECT state FROM events WHERE event_id=%s', (event,)).fetchone() != ('live',):
            raise ValueError('Для окремого виміру нової публікації потрібна активна тестова подія')
        prior = tx.execute('SELECT coalesce(max(version),0) FROM leaderboard_snapshots WHERE event_id=%s', (event,)).fetchone()[0]
    t = time.perf_counter()
    snap = LeaderboardPublisher().publish_snapshot(event, False)
    elapsed = time.perf_counter() - t
    if snap.version <= prior:
        raise ValueError('Видавець не створив нову версію')
    return {'version': snap.version, 'build_publish_seconds': elapsed}


def paths():
    return {mode: {k: m[k] for k in (HITS, MISSES)} for mode in URL for m in [get(mode, '/metrics')]}


def profile(event, version):
    # Включає повний вміст сторінок, а не лише HTTP 200 чи число рядків.
    head = page(event, 'postgres', version=version)
    pages = math.ceil(head['total_entries'] / head['page_size'])
    if pages < 1:
        raise ValueError('Порожній набір даних для P3')
    digest = hashlib.sha256()
    n = 0
    for i in range(1, pages + 1):
        a = page(event, 'redis', i, version)
        b = page(event, 'postgres', i, version)
        if a != b or (a['event_id'], a['page'], a['version']) != (event, i, version):
            raise ValueError(f'Різний вміст/метадані сторінки {i}')
        n += len(a['rows'])
        digest.update(json.dumps(a, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode())
    if n != head['total_entries']:
        raise ValueError('Кількість рядків сторінок не збігається з метаданими')
    return {'version': version, 'pages': pages, 'page_size': head['page_size'], 'rows': n,
            'content_sha256': digest.hexdigest()}


def begin(event, version, pages):
    # Не подовжуємо TTL та не змінюємо ключі поза самим застосунком: якщо старий ключ
    # закінчиться всередині вікна, порівняння має це виявити, а не видати fallback за Redis.
    r = cache()
    for i in range(1, pages + 1):
        key = f'competition:leaderboard:{event}:v:{version}:p:{i}'
        ttl = r.ttl(key)
        if 0 <= ttl < 90:
            # Лише видаляємо кеш однієї відомої тестової сторінки. Наступний публічний
            # запит прогріває її через штатне читання; це не входить у вимірюване вікно.
            r.delete(key)
        page(event, 'postgres', i, version)
        page(event, 'redis', i, version)
    before = paths()
    for mode in URL:
        page(event, mode, 1, version)
    after = paths()
    for mode in URL:
        for k in (HITS, MISSES):
            want = int((mode == 'redis') == (k == HITS))
            if after[mode][k] - before[mode][k] != want:
                raise RuntimeError(f'Непідтверджений шлях читання {mode}: {before} -> {after}')
    return sample()


def sample():
    # Окрема транзакція, один знімок статистики; PostgreSQL включає також publisher і цей монітор.
    with connect() as tx:
        cur = tx.execute('''SELECT xact_commit,xact_rollback,blks_read,blks_hit,tup_returned,tup_fetched,
                            tup_inserted,tup_updated,tup_deleted FROM pg_stat_database WHERE datname=current_database()''')
        pg = dict(zip([x.name for x in cur.description], cur.fetchone()))
    return {'time': time.time(), 'paths': paths(), 'postgres': pg}


def wait_public(event, entry, solves, start):
    waiting = set(URL)
    observed = {}
    # Читаємо latest через HTTP, решту сторінок закріплюємо за побаченою версією.
    # Не підмінюємо час готовності built_at або віком попереднього знімка.
    while time.monotonic() - start < 12:
        for mode in sorted(waiting):
            first = page(event, mode)
            for i in range(1, math.ceil(first['total_entries'] / first['page_size']) + 1):
                p = first if i == 1 else page(event, mode, i, first['version'])
                if any(r['entry_id'] == entry and r['solves'] >= solves for r in p['rows']):
                    observed[mode] = {'seconds': time.monotonic()-start, 'version': p['version']}
                    waiting.remove(mode)
                    break
        if not waiting:
            return observed
        time.sleep(0.05)
    raise TimeoutError(f'Зміна {entry} не з’явилась у latest: {waiting}')


def freshness(event, integrated):
    observed = []
    if integrated:
        # Реальний worker створює Solve під час цього вікна. Між двома SELECT лежить
        # COMMIT; відлік від ПОЧАТКУ попереднього SELECT дає консервативну верхню межу.
        def counts():
            with connect() as tx:
                return dict(tx.execute('SELECT entry_id,count(*) FROM solves WHERE event_id=%s GROUP BY entry_id', (event,)).fetchall())
        left = time.monotonic()
        old = counts()
        deadline = left + 20
        while time.monotonic() < deadline and len(observed) < 5:
            time.sleep(0.05)
            now = time.monotonic()
            new = counts()
            for entry, count in new.items():
                if count > old.get(entry, 0):
                    observed.append({'entry_id': entry, 'visible': wait_public(event, entry, count, left)})
            left, old = now, new
        if not observed:
            raise ValueError('Немає нового Solve у вікні інтегрованого P3: подайте правильні відповіді через справжній worker')
    else:
        for n in range(2, 7):
            with connect() as tx:
                entry = fact(tx, event, n)
                # Безпосередньо перед COMMIT; верхня межа включає повернення успішного COMMIT.
                start = time.monotonic()
            observed.append({'entry_id': entry, 'visible': wait_public(event, entry, 1, start)})
    return observed


def seal(event):
    # Закрити лише нову автономну подію через штатний бар’єр вузлів. Інші події не чіпаємо.
    if not event.startswith('P3-'):
        raise ValueError(event)
    with connect() as tx:
        for ingress in os.getenv('EXPECTED_INGRESS_IDS', 'A,B').split(','):
            ingress = ingress.strip()
            tx.execute('''INSERT INTO ingress_runs(ingress_run_id,event_id,ingress_id,status,drained_at)
                          VALUES (%s,%s,%s,'drained',now())''', (event+'-'+ingress, event, ingress))
        tx.execute("UPDATE events SET end_at=now(),state='finalizing' WHERE event_id=%s", (event,))
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        final = page(event, 'postgres')
        if final['final']:
            return {'version': final['version']}
        time.sleep(0.1)
    raise TimeoutError('Publisher не завершив тестову подію')


def integration(event):
    # Автономні таблиці tests/profile не мають автора каталогу та ключа квитанції.
    with connect() as tx:
        row = tx.execute('SELECT owner_id, module_key FROM events WHERE event_id=%s', (event,)).fetchone()
        if row is None:
            raise ValueError('У справжньому каталозі немає зазначеної події')
        tx.execute('SELECT author_id,idempotency_key FROM submissions LIMIT 0')
    return {'event_in_catalog': True, 'module_key': row[1], 'receipt_columns_present': True}


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('action', choices=['seed','build','profile','begin','sample','freshness','seal','integration'])
    p.add_argument('event')
    p.add_argument('--version', type=int)
    p.add_argument('--pages', type=int)
    p.add_argument('--integrated', action='store_true')
    a = p.parse_args()
    actions = {'integration': lambda: integration(a.event), 'seed': lambda: seed(a.event), 'build': lambda: timed_build(a.event),
               'profile': lambda: profile(a.event, a.version), 'begin': lambda: begin(a.event, a.version, a.pages),
               'sample': sample, 'freshness': lambda: freshness(a.event, a.integrated), 'seal': lambda: seal(a.event)}
    print(json.dumps(actions[a.action](), ensure_ascii=True))
