"""Підготовка, спостереження та незалежна звірка локального інтегрованого тесту.

stdout — один JSON. Результат seed приватний: передавати лише генератору, не до звіту.
Seed не подає жодної спроби: множина квитанцій генератора має точно збігтися з журналом.
"""
import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from psycopg.rows import dict_row

from competition_engine.scoring.db import connect

GATEWAY = 'http://gateway'
MIB = 1024 ** 2
SCORING = {'first_points': 120, 'base_points': 100, 'decay': 1, 'floor': 1}
P2_TASKS = 8
UUID_PATTERN = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


class ProbeError(Exception):
    """Безпечна для звіту помилка: не містить секретів чи тіла HTTP-відповіді."""


def require(ok, message):
    if not ok:
        raise ProbeError(message)


def check_profile():
    db = urlsplit(os.getenv('DATABASE_URL', ''))
    require(os.getenv('DEPLOYMENT_PROFILE') == 'integrated' and db.hostname == 'postgres'
            and db.path == '/competition' and db.port in (None, 5432) and not db.query,
            'Потрібен контейнер із локальною інтегрованою БД Compose.')


def checked(response, status):
    require(response.status_code == status,
            f'{response.request.method} {response.request.url.path}: HTTP {response.status_code}, очікували {status}.')
    return response.json()


def iso(value):
    return value.isoformat().replace('+00:00', 'Z')


def seed(run_id, participants, event_seconds, *, p2=False):
    from competition_engine.catalog.auth import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE, hash_password

    check_profile()
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', run_id) and os.getenv('LOAD_RUN_ID') == run_id
            and os.getenv('S3_ENDPOINT_PUBLIC') == os.getenv('S3_ENDPOINT_INTERNAL') == 'http://files:9000',
            'Seed дозволено лише для позначеного локального запуску навантаження.')
    require(participants >= 2 and event_seconds > 0, 'Потрібні кілька учасників та додатна тривалість.')
    password = os.environ['DEMO_PASSWORD']
    names = [f'load-{run_id}-{i:05d}' for i in range(participants)]
    digest = hash_password(password)
    # У каталогу немає маршруту створення облікового запису. Це єдиний запис проби напряму до БД.
    with connect() as tx, tx.cursor() as cursor:
        cursor.executemany("INSERT INTO users (user_id,login,public_name,password_hash,role) "
                           "VALUES (%s,%s,%s,%s,'participant')",
                           ((name, name, f'Учасник {i + 1:05d}', digest) for i, name in enumerate(names)))

    with httpx.Client(base_url=GATEWAY, timeout=60, trust_env=False) as http, ThreadPoolExecutor(max_workers=6) as pool:
        # Один пул HTTP-з'єднань; cookie кожного запиту явна, не з загальної cookie jar.
        def login(name):
            response = http.post('/sessions', json={'login': name, 'password': password}, headers={'Cookie': ''})
            require(checked(response, 201)['user_id'] == name, 'Сесія не належить очікуваному учаснику.')
            return {'token': response.cookies[SESSION_COOKIE], 'csrf': response.cookies[CSRF_COOKIE]}

        def post(person, path, status, **kwargs):
            headers = {'Cookie': f"{SESSION_COOKIE}={person['token']}; {CSRF_COOKIE}={person['csrf']}",
                       CSRF_HEADER: person['csrf']}
            return checked(http.post(path, headers=headers, **kwargs), status)

        owner = login('org')
        users = list(pool.map(login, names))
        # Вхід зі scrypt відбувся ДО обчислення вікна реєстрації. Запас включає два завантаження в S3.
        start = datetime.now(timezone.utc) + timedelta(seconds=25 + participants // 15)
        end = start + timedelta(seconds=event_seconds)
        event = post(owner, '/events', 201, json={
            'title': 'Навантажувальне змагання ' + run_id, 'description': 'Синтетичні учасники та матеріали.',
            'mode': 'individual', 'timezone': 'UTC', 'module_key': 'ctf', 'start_at': iso(start), 'end_at': iso(end)})
        event_id = event['event_id']
        path = f'/events/{event_id}'
        track = post(owner, path + '/tracks', 201, json={'title': 'Контрольний напрям'})['track_id']

        def task(title, flag, **rule):
            return post(owner, path + '/tasks', 201, json={
                'track_id': track, 'title': title, 'statement': 'Введіть контрольну відповідь.',
                'checker_type': 'exact_flag_v1', 'checker_version': '1', 'checker_config': {'expected_answer': flag},
                'scoring_config': SCORING, **rule})['task_id']

        if p2:
            open_tasks = []
            for i in range(P2_TASKS):
                flag = secrets.token_hex(16)
                open_tasks.append({'task_id': task(f'P2-{i + 1}', flag, unlock_rule='at_start'), 'flag': flag})
            fixture = {'tasks': open_tasks}
        else:
            flag_a, flag_b = secrets.token_hex(16), secrets.token_hex(16)
            task_a = task('A', flag_a, unlock_rule='at_start')
            task_b = task('B', flag_b, unlock_rule='after_solve', prerequisite_task_id=task_a)
            attachments = []
            for size in (MIB, 25 * MIB):
                # Фіксований несекретний вміст незалежний від ID запуску, сесій та відповідей завдань.
                data = hashlib.shake_256(f'integrated-attachment-v1:{size}'.encode('ascii')).digest(size)
                attachment = post(owner, f'/tasks/{task_a}/attachments', 201,
                                  files={'file': (f'{size // MIB}MiB.bin', data, 'application/octet-stream')})
                require(attachment['size_bytes'] == size, 'Розмір прийнятого вкладення не збігається з оригіналом.')
                attachments.append({'attachment_id': attachment['attachment_id'], 'size_bytes': size,
                                    'sha256': hashlib.sha256(data).hexdigest()})
                del data
            fixture = {'task_a': task_a, 'task_b': task_b, 'flag_a': flag_a, 'flag_b': flag_b,
                       'attachments': attachments}
        require(post(owner, path + '/publish', 200)['state'] == 'scheduled', 'Подія не перейшла до scheduled.')

        def register(person):
            entry = post(person, path + '/entries', 201, json={'action': 'individual'})['entry']
            require(entry['event_id'] == event_id, 'Реєстрація не належить тестовій події.')
            return {**person, 'entry_id': entry['entry_id']}

        users = list(pool.map(register, users))
        require(len({user['entry_id'] for user in users}) == participants and datetime.now(timezone.utc) < start,
                'До початку події не зареєстровано потрібну кількість різних учасників.')
    return {**fixture, 'event_id': event_id, 'users': users, 'start_at': iso(start), 'end_at': iso(end)}


def sample(event_id, http, nodes=('A', 'B')):
    """Один зріз журналу події; накопичувальні лічильники postgres стосуються всієї її БД."""
    with connect() as tx, tx.cursor(row_factory=dict_row) as cursor:
        cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        cursor.execute('''SELECT extract(epoch FROM statement_timestamp())::float8 AS time,
            count(*) FILTER (WHERE status = 'pending') AS pending,
            count(*) FILTER (WHERE status = 'processing_error') AS processing_error,
            COALESCE(extract(epoch FROM statement_timestamp() - min(received_at) FILTER (WHERE status = 'pending')),
                     0)::float8 AS oldest_pending_s,
            count(*) FILTER (WHERE status IN ('correct','already_solved','incorrect')) AS checked,
            max(extract(epoch FROM checked_at - received_at))::float8 AS max_check_lag_s
            FROM submissions WHERE event_id=%s''', (event_id,))
        result = cursor.fetchone()
        cursor.execute('''SELECT e.state, (SELECT count(*) FROM solves WHERE event_id=e.event_id) AS solves,
            s.version, COALESCE(s.final, false) AS final, CASE WHEN s.final THEN s.version END AS final_version
            FROM events e LEFT JOIN LATERAL (SELECT version, final FROM leaderboard_snapshots
                WHERE event_id=e.event_id AND status='ready' ORDER BY version DESC LIMIT 1) s ON true
            WHERE e.event_id=%s''', (event_id,))
        event = cursor.fetchone()
        require(event is not None, 'Подію не знайдено.')
        result.update(event)
        # deadlocks — накопичувальний лічильник; lock_waiting_sessions — миттєвий зріз, не сума очікувань.
        cursor.execute('''SELECT numbackends,xact_commit,xact_rollback,blks_read,blks_hit,tup_returned,tup_fetched,
            tup_inserted,tup_updated,tup_deleted,temp_files,temp_bytes,deadlocks,
            (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock'
                AND pid<>pg_backend_pid()) AS lock_waiting_sessions FROM pg_stat_database
            WHERE datname=current_database()''')
        result['postgres'] = cursor.fetchone()
    # Це діагностика процесів, а не трафік змагання: gateway не дає адресно прочитати обидва вузли.
    result['cache'] = {}
    keys = ('competition_snapshot_cache_hits_total', 'competition_snapshot_cache_misses_total')
    for node in nodes:
        try:
            response = http.get(f'http://api-{node.lower()}:8000/metrics/leaderboard')
            response.raise_for_status()
            metrics = response.json()
            result['cache'][node] = {k: metrics[k] for k in keys}
        except (httpx.RequestError, httpx.HTTPStatusError, KeyError, ValueError, TypeError):
            result['cache'][node] = None
    return result


def check_public_pages(http, event_id, snapshot, rows, differences):
    from competition_engine.contracts.types import LeaderboardPage

    version, built_at, page_size, total = snapshot
    pages = max(1, (total + page_size - 1) // page_size)
    for number in range(1, pages + 1):
        # Спочатку latest через gateway, далі сторінки тієї самої версії. Не довіряємо кількості з HTTP.
        params = {} if number == 1 else {'version': version, 'page': number}
        page = LeaderboardPage.model_validate(checked(http.get(f'/events/{event_id}/leaderboard', params=params), 200))
        if ((page.event_id, page.version, page.built_at, page.page, page.page_size, page.total_entries, page.final)
                != (event_id, version, built_at, number, page_size, total, True)):
            differences.append(f'Метадані фінальної сторінки {number} відрізняються.')
        actual = [(r.entry_id, r.display_name, r.points, r.firsts, r.solves, r.rank) for r in page.rows]
        if actual != rows[(number - 1) * page_size:number * page_size]:
            differences.append(f'Вміст або порядок рядків фінальної сторінки {number} відрізняється.')
    return pages


def _p2_accounting(tx, event_id, differences):
    # Однакові ключі контрольного повтору повинні залишити лише один запис-якір на завдання.
    # Перевіряємо також реальний вердикт КОЖНОЇ заявки за класом відповіді генератора.
    groups = tx.execute('''SELECT task_id, count(*), count(*) FILTER (WHERE idempotency_key ~ '^p2-anchor-[0-9]+$'),
        bool_and(CASE WHEN idempotency_key ~ '^p2-good-[0-9]+$' THEN correct IS TRUE
                      WHEN idempotency_key ~ '^p2-(bad|anchor)-[0-9]+$' THEN correct IS FALSE
                      ELSE false END), max(received_at), max(checked_at)
        FROM submissions WHERE event_id=%s GROUP BY task_id''', (event_id,)).fetchall()
    if len(groups) != P2_TASKS or any(anchors != 1 or not verdicts for _, _, anchors, verdicts, _, _ in groups):
        differences.append('Кількість P2-якорів або вердикти для відправлених відповідей відрізняються.')
    return {'task_attempts': {task: count for task, count, *_ in groups},
            'db_last_received_epoch': max((r[4].timestamp() for r in groups), default=None),
            'db_last_checked_epoch': max((r[5].timestamp() for r in groups if r[5]), default=None)}


def verify(event_id, receipts, *, p2=False):
    from competition_engine.scoring.reconcile import reconcile

    require(isinstance(receipts, list) and all(isinstance(s, str) and UUID_PATTERN.fullmatch(s) for s in receipts),
            'На stdin потрібен JSON-масив ID квитанцій.')
    acknowledged = set(receipts)  # ідемпотентний повтор може повернути ту саму квитанцію
    with httpx.Client(base_url=GATEWAY, timeout=5, trust_env=False) as http:
        deadline = time.monotonic() + 20
        while (state := checked(http.get(f'/events/{event_id}'), 200)['state']) != 'finished':
            if time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        report = reconcile(event_id, acknowledged)
        differences = report['differences']
        if state != 'finished':
            differences.append('Через gateway не підтверджено стан finished до завершення очікування.')
        with connect() as tx:
            tx.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            attempts = tx.execute('SELECT submission_id, entry_id, status FROM submissions WHERE event_id=%s',
                                  (event_id,)).fetchall()
            tasks = tx.execute('SELECT task_id, unlock_rule, prerequisite_task_id FROM tasks WHERE event_id=%s',
                               (event_id,)).fetchall()
            finals = tx.execute('''SELECT snapshot_id, version, built_at, page_size, total_entries
                FROM leaderboard_snapshots WHERE event_id=%s AND final AND status='ready' ''', (event_id,)).fetchall()
            rows = tx.execute('''SELECT entry_id, display_name, points, firsts, solves, rank
                FROM leaderboard_snapshot_rows WHERE snapshot_id=%s ORDER BY rank, entry_id COLLATE "C"''',
                              (finals[0][0],)).fetchall() if len(finals) == 1 else []
            p2_evidence = _p2_accounting(tx, event_id, differences) if p2 else {}

        # reconcile незалежно обчислює бали, first blood і всі місця; додатково доводимо повноту
        # квитанцій У ДВОХ напрямках та наявність справжніх результатів для обох правил відкриття.
        journal = {r[0] for r in attempts}
        statuses = Counter(r[2] for r in attempts)
        distinct_entries = len({r[1] for r in attempts})
        solving_entries = len({r[1] for r in attempts if r[2] in ('correct', 'already_solved')})
        if not acknowledged or acknowledged != journal:
            differences.append('Множини підтверджених та записаних квитанцій не збігаються або порожні.')
        if not statuses['correct'] or not statuses['incorrect'] or solving_entries < 2:
            differences.append('Потрібні правильні й хибні спроби та щонайменше два різні розв’язники.')
        initial = [t for t, rule, _ in tasks if rule == 'at_start']
        if p2:
            if len(tasks) != P2_TASKS or len(initial) != P2_TASKS or set(initial) != set(p2_evidence['task_attempts']):
                differences.append('Потрібні спроби на всіх восьми відкритих зі старту завданнях P2.')
        else:
            dependent = [t for t, rule, pre in tasks if rule == 'after_solve' and pre in initial]
            if (len(tasks) != 2 or len(initial) != 1 or len(dependent) != 1
                    or set(report['winners']) != set(initial + dependent)):
                differences.append('Не підтверджено first blood на A та розв’язаному після A завданні B.')
        pages = 0
        if len(finals) != 1:
            differences.append('Потрібен рівно один готовий фінальний знімок.')
        else:
            _, version, _, _, total = finals[0]
            if version != report['snapshot_version'] or total != len(rows) or total != report['rows']:
                differences.append('Фінальна версія чи кількість рядків не збігаються зі звіркою.')
            pages = check_public_pages(http, event_id, finals[0][1:], rows, differences)
    return {**report, **p2_evidence, 'ok': not differences, 'acknowledged_unique': len(acknowledged),
            'ack_without_journal': len(acknowledged - journal), 'journal_without_ack': len(journal - acknowledged),
            'statuses': dict(statuses), 'distinct_entries': distinct_entries, 'solving_entries': solving_entries,
            'final_snapshots': len(finals), 'public_pages_checked': pages}


def storage(event_id):
    from competition_engine.catalog.files import S3ObjectStore
    with connect() as tx:
        rows = tx.execute('SELECT object_key,file_name,media_type FROM attachments JOIN tasks USING(task_id) '
                          "WHERE event_id=%s AND status='ready' ORDER BY size_bytes", (event_id,)).fetchall()
    files = []
    store = S3ObjectStore()
    with httpx.Client(timeout=30, trust_env=False) as http:
        for key,name,media in rows:
            digest, size = hashlib.sha256(), 0
            with http.stream('GET',store.presign_get(key,name,media,60)) as response:
                require(response.status_code == 200, 'Вкладення не відновлено.')
                for block in response.iter_bytes():
                    digest.update(block)
                    size += len(block)
            files.append({'size_bytes':size,'sha256':digest.hexdigest()})
    return {'files': files}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    seeding = commands.add_parser('seed')
    seeding.add_argument('run_id')
    seeding.add_argument('participants', type=int)
    seeding.add_argument('event_seconds', type=int)
    seeding.add_argument('--p2', action='store_true', help='Фінішний мікс: вісім відкритих завдань без вкладень.')
    watch = commands.add_parser('watch')
    watch.add_argument('event_id')
    watch.add_argument('--nodes', type=int, choices=(1, 2), default=2)
    verification = commands.add_parser('verify')
    verification.add_argument('event_id')
    verification.add_argument('--p2', action='store_true', help='Звірити всі вердикти та розподіл заявок фінішу.')
    commands.add_parser('storage').add_argument('event_id')
    args = parser.parse_args()
    try:
        if args.action == 'seed':
            result = seed(args.run_id, args.participants, args.event_seconds, p2=args.p2)
        else:
            check_profile()
            require(UUID_PATTERN.fullmatch(args.event_id), 'Очікується ID події, створеної через API.')
            if args.action == 'watch':
                # Один процес і пули з'єднань на весь дослід: монітор не створює
                # новий Python та десятки імпортів кожну секунду поряд із сервером.
                with httpx.Client(timeout=0.4, trust_env=False) as http:
                    while True:
                        result = sample(args.event_id, http, ('A', 'B')[:args.nodes])
                        print(json.dumps(result, separators=(',', ':')), flush=True)
                        if result['state'] == 'finished':
                            return 0
                        time.sleep(1)
            result = (storage(args.event_id) if args.action == 'storage'
                      else verify(args.event_id, json.load(sys.stdin), p2=args.p2))
    except ProbeError as exc:
        result = {'ok': False, 'error': str(exc)}
    except Exception as exc:
        # Зокрема psycopg може включити failing row, httpx — URL: не друкуємо сирих винятків/traceback.
        result = {'ok': False, 'error': f'Не вдалося виконати {args.action}: {type(exc).__name__}.'}
    print(json.dumps(result, ensure_ascii=True, separators=(',', ':')))
    return 1 if result.get('ok') is False else 0


if __name__ == '__main__':
    sys.exit(main())
