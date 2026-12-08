"""Виконується лише всередині api-a профілю catalog; stdout — один JSON для драйвера P1.

Дії: seed, sessions, urls, verify. Сесійні токени й підписані URL повертаються драйверу лише через stdout
і передаються в контейнер k6 без запису на диск хоста.
"""
import argparse
import hashlib
import io
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.request import urlopen
from uuid import uuid4

from psycopg.types.json import Jsonb

from competition_engine.catalog.audit import AuditWriter
from competition_engine.catalog.auth import SESSION_TTL, SessionService
from competition_engine.catalog.db import connect
from competition_engine.catalog.events import EventService
from competition_engine.catalog.files import AttachmentService, S3ObjectStore
from competition_engine.catalog.modules import ModuleRegistry
from competition_engine.contracts.types import CheckerInput
from competition_engine.modules.ctf.module import DEFAULT_SCORING, CtfModule
from tests.catalog_doubles import FixtureProgressReader

SIZES = {'1mb': 1024 * 1024, '25mb': 25 * 1024 * 1024}
# Підписи для генератора k6: він працює в мережі Compose і бачить сховище як files:9000.
INTERNAL_PUBLIC = 'http://files:9000'


class _Upload:
    def __init__(self, name, data):
        self.filename, self.content_type, self.file = name, 'application/octet-stream', io.BytesIO(data)


def payload(seed: str, label: str, size: int) -> bytes:
    """Детерміновані нестискувані байти: SHA-256 у режимі лічильника."""
    out = bytearray()
    block = 0
    while len(out) < size:
        out += hashlib.sha256(f'{seed}:{label}:{block}'.encode()).digest() * 1024
        block += 1
    return bytes(out[:size])


def store(public: str | None = None) -> S3ObjectStore:
    if public:
        os.environ['S3_ENDPOINT_PUBLIC'] = public
    return S3ObjectStore()


def files_service(public: str | None = None) -> AttachmentService:
    return AttachmentService(store(public), FixtureProgressReader(), AuditWriter())


def seed(event: str, participants: int, distinct: int, dataset_seed: str) -> dict:
    if not event.startswith('P1-'):
        raise ValueError('Для автономного seed потрібна окрема подія P1-*')
    owner = event + '-org'
    now = datetime.now(timezone.utc)
    start, end = now - timedelta(minutes=1), now + timedelta(hours=6)
    module = CtfModule()
    with connect() as tx:
        # Пароль вимкнено: учасники P1 отримують сесії напряму, логін не є частиною досліду.
        tx.execute('''INSERT INTO users (user_id, login, public_name, password_hash, role)
                      VALUES (%s,%s,'P1 організатор','disabled','organizer')''', (owner, owner))
        tx.execute('''INSERT INTO users (user_id, login, public_name, password_hash, role)
                      SELECT %s || '-u' || lpad(i::text,4,'0'), %s || '-u' || lpad(i::text,4,'0'),
                             'P1 ' || i, 'disabled', 'participant' FROM generate_series(1,%s) i''',
                   (event, event, participants))
        tx.execute('''INSERT INTO events (event_id, owner_id, title, description, mode, timezone, start_at, end_at,
                                          module_key, module_version)
                      VALUES (%s,%s,'P1 стартовий пік','','individual','UTC',%s,%s,%s,%s)''',
                   (event, owner, start, end, module.module_key, module.version))
        tx.execute("INSERT INTO tracks (track_id, event_id, title) VALUES (%s,%s,'P1')", (event + '-track', event))
        config = module.build_task_config(event + '-task', 1, 'exact_flag_v1', '1',
                                          CheckerInput(expected_answer='flag-p1'), DEFAULT_SCORING)
        tx.execute('''INSERT INTO tasks (task_id, event_id, track_id, title, statement, unlock_rule, checker_type,
                                         checker_version, checker_config_private, scoring_config)
                      VALUES (%s,%s,%s,'Матеріали','Файли стартового піку','at_start','exact_flag_v1','1',%s,%s)''',
                   (event + '-task', event, event + '-track', Jsonb(config.model_dump(mode='json')),
                    Jsonb(DEFAULT_SCORING.model_dump(mode='json'))))
        tx.execute('''INSERT INTO entries (entry_id, event_id, kind, display_name)
                      SELECT user_id, %s, 'individual', public_name FROM users WHERE user_id LIKE %s''',
                   (event, event + '-u%'))
        tx.execute('''INSERT INTO memberships (event_id, entry_id, user_id)
                      SELECT %s, user_id, user_id FROM users WHERE user_id LIKE %s''', (event, event + '-u%'))
    files = files_service()
    store().ensure_bucket()
    attachments: dict = {}
    upload_seconds = []
    for size_key, size in SIZES.items():
        ids = []
        for n in range(1 + distinct):  # [0] — популярний файл, далі — різні
            label = f'{size_key}-{n:02}'
            started = time.perf_counter()
            view = files.store_attachment(event + '-task', owner, _Upload(label + '.bin', payload(dataset_seed, label, size)))
            upload_seconds.append(time.perf_counter() - started)
            ids.append(view.attachment_id)
        attachments[size_key] = {'popular': ids[0], 'distinct': ids[1:]}
    EventService(ModuleRegistry([module]), AuditWriter()).publish_event(event, owner, at=start - timedelta(minutes=5))
    return {'event': event, 'task_id': event + '-task', 'participants': participants, 'distinct_files': distinct,
            'dataset_seed': dataset_seed, 'sizes': SIZES, 'attachments': attachments,
            'window': {'start_at': start.isoformat(), 'end_at': end.isoformat()},
            'upload_seconds': {'count': len(upload_seconds), 'total': sum(upload_seconds)}}


def participants(event: str) -> list[str]:
    with connect() as tx:
        return [r[0] for r in tx.execute('SELECT user_id FROM memberships WHERE event_id=%s ORDER BY user_id',
                                         (event,)).fetchall()]


def sessions(event: str) -> dict:
    """Нові сесії для всіх учасників: ті самі дайджести, що створює SessionService.authenticate."""
    service = SessionService()
    result = []
    with connect() as tx:
        for user_id in participants(event):
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            tx.execute('''INSERT INTO user_sessions (session_id, user_id, token_digest, csrf_digest, expires_at)
                          VALUES (%s,%s,%s,%s,%s)''',
                       (str(uuid4()), user_id, service._digest(token, b'session'), service._digest(csrf, b'csrf'),
                        datetime.now(timezone.utc) + SESSION_TTL))
            result.append({'token': token, 'csrf': csrf})
    return {'sessions': result}


def urls(event: str, size_key: str, mode: str, attachments: dict) -> dict:
    """Підписані URL через справжній AttachmentService.issue_link — по одному на учасника."""
    files = files_service(INTERNAL_PUBLIC)
    targets = [attachments[size_key]['popular']] if mode == 'popular' else attachments[size_key]['distinct']
    now = datetime.now(timezone.utc)
    links = []
    for i, user_id in enumerate(participants(event)):
        link = files.issue_link(event + '-task', targets[i % len(targets)], user_id, now)
        links.append(link.download_url)
    return {'urls': links, 'issued_at': now.isoformat()}


def verify(event: str, attachments: dict) -> dict:
    """Кожен об’єкт завантажується один раз і звіряється з розміром і SHA-256 у БД."""
    s = store(INTERNAL_PUBLIC)
    checked = {}
    with connect() as tx:
        rows = tx.execute('''SELECT attachment_id, object_key, file_name, size_bytes, checksum_sha256, status
                             FROM attachments WHERE task_id=%s''', (event + '-task',)).fetchall()
    for attachment_id, key, name, size, checksum, status in rows:
        with urlopen(s.presign_get(key, name, 'application/octet-stream', 60), timeout=60) as response:
            body = response.read()
        checked[attachment_id] = {'status': status, 'size_ok': len(body) == size,
                                  'sha256_ok': hashlib.sha256(body).hexdigest() == checksum}
    ok = all(v['status'] == 'ready' and v['size_ok'] and v['sha256_ok'] for v in checked.values())
    expected = sum(1 + len(v['distinct']) for v in attachments.values())
    return {'objects': len(checked), 'expected': expected, 'all_match': ok and len(checked) == expected}


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('action', choices=('seed', 'sessions', 'urls', 'verify'))
    p.add_argument('event')
    p.add_argument('--participants', type=int, default=300)
    p.add_argument('--distinct', type=int, default=8)
    p.add_argument('--dataset-seed', default='p1')
    p.add_argument('--size', choices=tuple(SIZES))
    p.add_argument('--mode', choices=('popular', 'distinct'))
    p.add_argument('--attachments', help='JSON з результату seed (скрипт сам приходить через stdin)')
    a = p.parse_args()
    attachments = json.loads(a.attachments) if a.attachments else None
    if a.action == 'seed':
        out = seed(a.event, a.participants, a.distinct, a.dataset_seed)
    elif a.action == 'sessions':
        out = sessions(a.event)
    elif a.action == 'urls':
        out = urls(a.event, a.size, a.mode, attachments)
    else:
        out = verify(a.event, attachments)
    print(json.dumps(out, ensure_ascii=False))
