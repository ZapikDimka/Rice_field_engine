"""Демодані профілю catalog: подія E1 з Competition_Contract_Examples.json, облікові записи та вкладення.

Повторний запуск не дублює даних. Пароль усіх демозаписів — DEMO_PASSWORD із .env.
"""
import argparse
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from psycopg.types.json import Jsonb

from competition_engine.contracts.types import AccountRole, CheckerInput, ScoringConfig
from competition_engine.catalog.audit import AuditWriter
from competition_engine.catalog.auth import hash_password
from competition_engine.catalog.db import connect
from competition_engine.catalog.events import EventService
from competition_engine.catalog.files import AttachmentService, S3ObjectStore
from competition_engine.catalog.modules import ModuleRegistry
from competition_engine.modules.ctf.module import CtfModule
from tests.catalog_doubles import FixtureProgressReader

EXAMPLES = Path(__file__).resolve().parents[2] / 'examples'
ORGANIZER = 'org'
PUBLIC_NAMES = {'org': 'Організатор', 'u1': 'Олена', 'u2': 'Андрій', 'u3': 'Марко', 'u4': 'Ірина'}
TRACKS = {'A': 'Реверс-інжиніринг', 'B': 'Реверс-інжиніринг', 'C': 'Цифрова форензика'}


class _Upload:
    def __init__(self, name: str, data: bytes, media_type: str):
        self.filename, self.content_type, self.file = name, media_type, io.BytesIO(data)


def seed(event_id: str = 'E1', start_in_minutes: int | None = None) -> None:
    data = json.loads((EXAMPLES / 'Competition_Contract_Examples.json').read_text(encoding='utf-8'))
    names = {r['entry_id']: r['display_name']
             for r in json.loads((EXAMPLES / 'Boundary_Examples.json').read_text(encoding='utf-8'))['leaderboard']['rows']}
    fixture = data['event']
    start = datetime.fromisoformat(fixture['start_at'])
    end = datetime.fromisoformat(fixture['end_at'])
    shift = timedelta(0)
    if start_in_minutes is not None:  # лише часова шкала копії; правила ті самі
        shift = datetime.now(timezone.utc) + timedelta(minutes=start_in_minutes) - start
    prefix = '' if event_id == fixture['event_id'] else f'{event_id}:'
    password = os.environ.get('DEMO_PASSWORD')
    if not password:
        raise SystemExit('Задайте DEMO_PASSWORD у .env')

    with connect() as tx:
        # Спільна БД integrated має справжні таблиці заліку замість підміни catalog_external.sql.
        integrated = os.getenv('DEPLOYMENT_PROFILE') == 'integrated'
        if not integrated and not tx.execute(
                "SELECT 1 FROM catalog_migrations WHERE name='tests/profile/catalog_external.sql'").fetchone():
            raise SystemExit('Seed дозволено лише в автономній схемі профілю catalog або в профілі integrated')
        for user_id, public_name in PUBLIC_NAMES.items():
            role = AccountRole.ORGANIZER if user_id == ORGANIZER else AccountRole.PARTICIPANT
            tx.execute('''INSERT INTO users (user_id, login, public_name, password_hash, role, timezone)
                          VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                       (user_id, user_id, public_name, hash_password(password), role.value,
                        {'u1': 'Europe/Kyiv', 'u2': 'America/New_York', 'u3': 'Asia/Tokyo'}.get(user_id, 'UTC')))
        existing = tx.execute('SELECT published_at FROM events WHERE event_id=%s', (event_id,)).fetchone()
        if existing and existing[0] is not None:
            print(f'{event_id}: уже створено й опубліковано')
            return
        module = CtfModule()
        if existing:
            print(f'{event_id}: чернетка є, продовжуємо з вкладень і публікації')
        else:
            insert_fixture(tx, event_id, prefix, data, names, start + shift, end + shift, shift, module)

    finish(event_id, prefix, data, start + shift)


def insert_fixture(tx, event_id, prefix, data, names, start, end, shift, module) -> None:
    fixture = data['event']
    tx.execute('''INSERT INTO events (event_id, owner_id, title, description, mode, timezone, start_at, end_at,
                                      module_key, module_version)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
               (event_id, ORGANIZER, 'Аналіз навчального інциденту',
                'Демонстраційна подія з контрольного набору ТЗ 0.2.', fixture['mode'], 'Europe/Kyiv',
                start, end, fixture['module'], module.version))
    tracks = {}
    for title in dict.fromkeys(TRACKS.values()):
        track_id = prefix + ('reverse' if title.startswith('Реверс') else 'forensics')
        tracks[title] = track_id
        tx.execute('INSERT INTO tracks (track_id, event_id, title, sort_order) VALUES (%s,%s,%s,%s)',
                   (track_id, event_id, title, len(tracks)))
    scoring = ScoringConfig.model_validate(data['scoring'])
    for task in data['tasks']:  # попередник іде раніше за залежне завдання
        task_id = prefix + task['task_id']
        private = module.build_task_config(task_id, 1, 'exact_flag_v1', '1',
                                           CheckerInput(expected_answer=task['demo_answer']), scoring)
        opens_at = datetime.fromisoformat(task['opens_at']) + shift if task.get('opens_at') else None
        tx.execute('''INSERT INTO tasks (task_id, event_id, track_id, title, statement, unlock_rule, opens_at,
                                         prerequisite_task_id, checker_type, checker_version,
                                         checker_config_private, scoring_config)
                      VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'exact_flag_v1','1',%s,%s)''',
                   (task_id, event_id, tracks[TRACKS[task['task_id']]], f"Завдання {task['task_id']}",
                    f"Знайдіть прапор завдання {task['task_id']}. Формат: flag-…",
                    task['unlock'], opens_at, prefix + task['prerequisite'] if task.get('prerequisite') else None,
                    Jsonb(private.model_dump(mode='json')), Jsonb(scoring.model_dump(mode='json'))))
    for entry_id in sorted(set(data['members'].values())):
        tx.execute("INSERT INTO entries (entry_id, event_id, kind, display_name) VALUES (%s,%s,'team',%s)",
                   (prefix + entry_id, event_id, names[entry_id]))
    for user_id, entry_id in data['members'].items():
        tx.execute('INSERT INTO memberships (event_id, entry_id, user_id) VALUES (%s,%s,%s)',
                   (event_id, prefix + entry_id, user_id))


def finish(event_id: str, prefix: str, data: dict, start: datetime) -> None:
    """Через справжні сервіси: файл у приватне сховище, перевірки публікації."""
    audit = AuditWriter()
    registry = ModuleRegistry([CtfModule()])
    object_store = S3ObjectStore()
    object_store.ensure_bucket()
    files = AttachmentService(object_store, FixtureProgressReader(), audit)
    with connect() as tx:
        ready = {r[0] for r in tx.execute("SELECT task_id FROM attachments WHERE status='ready'").fetchall()}
    for task in data['tasks']:
        if task.get('attachment_name') and prefix + task['task_id'] not in ready:
            files.store_attachment(prefix + task['task_id'], ORGANIZER,
                                   _Upload(task['attachment_name'], task['attachment_text'].encode('utf-8'),
                                           'text/plain'))
    published = EventService(registry, audit).publish_event(event_id, ORGANIZER, at=start - timedelta(hours=1))
    print(f'{event_id}: опубліковано, {published.start_at:%Y-%m-%d %H:%M} UTC — {published.end_at:%Y-%m-%d %H:%M} UTC')
    print('Входи: org (організатор), u1–u4 (учасники); пароль — DEMO_PASSWORD')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--event', default='E1', help='Інший ID для копії без очищення')
    parser.add_argument('--start-in-minutes', type=int, help='Копія з початком через N хвилин від зараз')
    args = parser.parse_args()
    seed(args.event, args.start_in_minutes)
