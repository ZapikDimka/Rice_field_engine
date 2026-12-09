"""Виконується лише всередині api-a профілю integrated; stdout — один JSON для драйвера P2.

Дії (поза виміряними вікнами):
  seed     — учасники прогону та їхні сесії (ті самі дайджести, що й SessionService.authenticate);
  event    — нова опублікована подія для одного вікна: усі учасники зареєстровані, K завдань at_start;
  ready    — подія live, обидва вузли мають запуск приймання, видавець уже опублікував знімок;
  window   — підсумок вікна з БД: квитанції за префіксом ключа, черга, час до вердикту, свіжість;
  finish   — дедлайн «зараз», очікування finished і незалежна звірка scoring.reconcile.
Сесійні токени повертаються драйверу лише через stdout і передаються в контейнер k6 без запису на диск хоста.
"""
import argparse
import json
import math
import secrets
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from psycopg.types.json import Jsonb

from competition_engine.catalog.audit import AuditWriter
from competition_engine.catalog.auth import SESSION_TTL, SessionService
from competition_engine.catalog.db import connect
from competition_engine.catalog.events import EventService
from competition_engine.catalog.modules import ModuleRegistry
from competition_engine.contracts.types import CheckerInput
from competition_engine.modules.ctf.module import DEFAULT_SCORING, CtfModule
from competition_engine.scoring.reconcile import reconcile


def flag(event: str, k: int) -> str:
    return f'flag-{event}-{k:02}'


def seed(run: str, participants: int) -> dict:
    """Користувачі прогону (організатор + учасники) і по одній сесії на учасника."""
    if not run.startswith('P2-'):
        raise ValueError('Для seed потрібен окремий префікс P2-*')
    service = SessionService()
    sessions = []
    with connect() as tx:
        # Пароль вимкнено: сесії видаються напряму, логін не входить у P2.
        tx.execute('''INSERT INTO users (user_id, login, public_name, password_hash, role)
                      VALUES (%s,%s,'P2 організатор','disabled','organizer')''', (run + '-org', run + '-org'))
        tx.execute('''INSERT INTO users (user_id, login, public_name, password_hash, role)
                      SELECT %s || '-u' || lpad(i::text,4,'0'), %s || '-u' || lpad(i::text,4,'0'),
                             'P2 ' || i, 'disabled', 'participant' FROM generate_series(1,%s) i''',
                   (run, run, participants))
        users = [r[0] for r in tx.execute("SELECT user_id FROM users WHERE user_id LIKE %s AND role='participant' "
                                          'ORDER BY user_id', (run + '-u%',)).fetchall()]
        for user_id in users:
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            tx.execute('''INSERT INTO user_sessions (session_id, user_id, token_digest, csrf_digest, expires_at)
                          VALUES (%s,%s,%s,%s,%s)''',
                       (str(uuid4()), user_id, service._digest(token, b'session'), service._digest(csrf, b'csrf'),
                        datetime.now(timezone.utc) + SESSION_TTL))
            sessions.append({'token': token, 'csrf': csrf})
    return {'participants': len(users), 'sessions': sessions}


def event(run: str, label: str, tasks: int) -> dict:
    """Окрема подія на вікно: однаковий початковий стан для кожного повтору (§12 «одна початкова копія»)."""
    event_id = f'{run}-{label}'
    owner = run + '-org'
    now = datetime.now(timezone.utc)
    module = CtfModule()
    task_ids = [f'{event_id}-t{k:02}' for k in range(tasks)]
    with connect() as tx:
        tx.execute('''INSERT INTO events (event_id, owner_id, title, description, mode, timezone, start_at, end_at,
                                          module_key, module_version)
                      VALUES (%s,%s,%s,'','individual','UTC',%s,%s,%s,%s)''',
                   (event_id, owner, 'P2 ' + label, now - timedelta(minutes=1), now + timedelta(hours=6),
                    module.module_key, module.version))
        tx.execute("INSERT INTO tracks (track_id, event_id, title) VALUES (%s,%s,'P2')", (event_id + '-track', event_id))
        for k, task_id in enumerate(task_ids):
            config = module.build_task_config(task_id, 1, 'exact_flag_v1', '1',
                                              CheckerInput(expected_answer=flag(event_id, k)), DEFAULT_SCORING)
            tx.execute('''INSERT INTO tasks (task_id, event_id, track_id, title, statement, unlock_rule, checker_type,
                                             checker_version, checker_config_private, scoring_config)
                          VALUES (%s,%s,%s,%s,'P2','at_start','exact_flag_v1','1',%s,%s)''',
                       (task_id, event_id, event_id + '-track', f'Завдання {k}',
                        Jsonb(config.model_dump(mode='json')), Jsonb(DEFAULT_SCORING.model_dump(mode='json'))))
        # entry_id глобально унікальний: окремий запис кожного учасника в кожній події вікна.
        tx.execute('''INSERT INTO entries (entry_id, event_id, kind, display_name)
                      SELECT %s || '-e' || right(user_id, 4), %s, 'individual', public_name FROM users
                       WHERE user_id LIKE %s AND role='participant' ''', (event_id, event_id, run + '-u%'))
        tx.execute('''INSERT INTO memberships (event_id, entry_id, user_id)
                      SELECT %s, %s || '-e' || right(user_id, 4), user_id FROM users
                       WHERE user_id LIKE %s AND role='participant' ''', (event_id, event_id, run + '-u%'))
    # Старт уже минув: штатна публікація одразу зберігає live (effective_state).
    EventService(ModuleRegistry([module]), AuditWriter()).publish_event(event_id, owner)
    return {'event': event_id, 'tasks': task_ids, 'flags': [flag(event_id, k) for k in range(tasks)]}


def ready(event_id: str, nodes: list[str], timeout: float) -> dict:
    """Чекаємо стан live, запуск приймання кожного вузла (такт життєвого циклу) і перший готовий знімок."""
    started = time.monotonic()
    while True:
        with connect() as tx:
            state = tx.execute('SELECT state FROM events WHERE event_id=%s', (event_id,)).fetchone()[0]
            runs = {r[0] for r in tx.execute("SELECT ingress_id FROM ingress_runs WHERE event_id=%s AND status='accepting'",
                                             (event_id,)).fetchall()}
            snap = tx.execute("SELECT count(*) FROM leaderboard_snapshots WHERE event_id=%s AND status='ready'",
                              (event_id,)).fetchone()[0]
        if state == 'live' and set(nodes) <= runs and snap:
            return {'state': state, 'runs': sorted(runs), 'snapshots': snap, 'seconds': time.monotonic() - started}
        if time.monotonic() - started > timeout:
            raise RuntimeError(f'Подія {event_id} не готова: state={state}, runs={sorted(runs)}, snapshots={snap}')
        time.sleep(0.2)


def nearest_rank(values: list[float], q: float) -> float | None:
    return sorted(values)[math.ceil(q * len(values)) - 1] if values else None


def window(event_id: str, prefix: str) -> dict:
    """Що зафіксувала БД для вікна: нові квитанції за префіксом ключа k6, вердикти й свіжість рейтингу."""
    with connect() as tx:
        rows = tx.execute('''SELECT status, count(*) FROM submissions
                              WHERE event_id=%s AND idempotency_key LIKE %s GROUP BY status''',
                          (event_id, prefix + '%')).fetchall()
        # Час від позначки приймання до вердикту worker-а (черга + перевірка + залік), сек.
        verdict = [r[0] for r in tx.execute('''SELECT extract(epoch FROM checked_at - received_at)::float8 FROM submissions
                                                WHERE event_id=%s AND checked_at IS NOT NULL''', (event_id,)).fetchall()]
        # Свіжість (оцінка з часових міток БД): від вердикту нового Solve до першого знімка, побудованого пізніше.
        fresh = [r[0] for r in tx.execute('''
            SELECT extract(epoch FROM (SELECT min(l.built_at) FROM leaderboard_snapshots l
                                        WHERE l.event_id = s.event_id AND l.status = 'ready'
                                          AND l.built_at >= s.checked_at) - s.checked_at)::float8
              FROM submissions s WHERE s.event_id=%s AND s.status='correct' ''', (event_id,)).fetchall()]
    by_status = {status: n for status, n in rows}
    unpublished = sum(v is None for v in fresh)
    fresh = [v for v in fresh if v is not None]
    return {'by_status': by_status, 'stored': sum(by_status.values()),
            'verdict_s': {'count': len(verdict), 'p50': nearest_rank(verdict, .5), 'p95': nearest_rank(verdict, .95),
                          'max': max(verdict, default=None)},
            'freshness_s': {'count': len(fresh), 'unpublished': unpublished, 'p50': nearest_rank(fresh, .5),
                            'p95': nearest_rank(fresh, .95), 'max': max(fresh, default=None)}}


def finish(event_id: str, timeout: float) -> dict:
    """Дедлайн «зараз»: такти вузлів закривають приймання, видавець будує фінальний знімок, далі — звірка."""
    with connect() as tx:
        tx.execute("UPDATE events SET end_at = clock_timestamp() WHERE event_id=%s AND state='live'", (event_id,))
    started = time.monotonic()
    while True:
        with connect() as tx:
            state = tx.execute('SELECT state FROM events WHERE event_id=%s', (event_id,)).fetchone()[0]
        if state == 'finished':
            break
        if time.monotonic() - started > timeout:
            raise RuntimeError(f'Подія {event_id} не перейшла у finished за {timeout} с (стан {state})')
        time.sleep(0.25)
    report = reconcile(event_id)
    report['finalize_seconds'] = time.monotonic() - started
    report['winners'] = len(report['winners'])
    return report


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('action', choices=('seed', 'event', 'ready', 'window', 'finish'))
    p.add_argument('target', help='префікс прогону P2-* (seed, event) або ID події')
    p.add_argument('--participants', type=int, default=200)
    p.add_argument('--label')
    p.add_argument('--tasks', type=int, default=10)
    p.add_argument('--nodes', default='A,B')
    p.add_argument('--prefix')
    p.add_argument('--timeout', type=float, default=60)
    a = p.parse_args()
    if a.action == 'seed':
        out = seed(a.target, a.participants)
    elif a.action == 'event':
        out = event(a.target, a.label, a.tasks)
    elif a.action == 'ready':
        out = ready(a.target, a.nodes.split(','), a.timeout)
    elif a.action == 'window':
        out = window(a.target, a.prefix)
    else:
        out = finish(a.target, a.timeout)
    print(json.dumps(out, ensure_ascii=False, default=str))
