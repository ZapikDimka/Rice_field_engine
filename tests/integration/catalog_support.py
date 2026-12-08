"""Спільна підготовка інтеграційних тестів каталогу: справжні PostgreSQL і S3, тестовий ProgressPort."""
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from competition_engine.catalog.auth import CSRF_COOKIE, hash_password
from competition_engine.catalog.db import connect
from competition_engine.catalog.files import S3ObjectStore
from competition_engine.catalog.runtime import build_catalog, create_app
from competition_engine.contracts.types import (
    CheckerInput, EntryRequest, EventCreate, TaskWrite, TrackInput,
)
from competition_engine.modules.ctf.module import DEFAULT_SCORING
from tests.catalog_doubles import FixtureProgressReader

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / 'contracts/types.schema.json').read_text(encoding='utf-8'))
PASSWORD = 'integration-password'
# Профіль scoring запускає tests/integration цілком: без БД і сховища каталогу ці тести пропускаються.
requires_catalog = pytest.mark.skipif(os.getenv('DEPLOYMENT_PROFILE') not in ('catalog', 'integrated'),
                                      reason='потрібен профіль catalog або integrated')
UTC = timezone.utc


def validate(name: str, body) -> None:
    Draft202012Validator({'$defs': SCHEMA['$defs'], '$ref': '#/$defs/' + name},
                         format_checker=FormatChecker()).validate(body)


def now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Stand:
    prefix: str
    catalog: object
    progress: FixtureProgressReader
    app: object

    def id(self, label: str) -> str:
        return self.prefix + label

    def user(self, label: str, role: str = 'participant', zone: str = 'UTC') -> str:
        user_id = self.id(label)
        with connect() as tx:
            tx.execute('''INSERT INTO users (user_id, login, public_name, password_hash, role, timezone)
                          VALUES (%s,%s,%s,%s,%s,%s)''', (user_id, user_id, label, hash_password(PASSWORD), role, zone))
        return user_id

    def client(self, user_id: str | None = None) -> TestClient:
        client = TestClient(self.app)
        if user_id is not None:
            response = client.post('/sessions', json={'login': user_id, 'password': PASSWORD})
            assert response.status_code == 201, response.text
            client.headers['X-CSRF-Token'] = client.cookies[CSRF_COOKIE]
        return client

    def event(self, owner: str, *, start: datetime, end: datetime, mode: str = 'team', zone: str = 'UTC') -> str:
        view = self.catalog.event_service.create_event(owner, EventCreate(
            title='Подія ' + self.prefix, description='Опис', timezone=zone, start_at=start, end_at=end,
            mode=mode, module_key='ctf'))
        return view.event_id

    def track(self, owner: str, event_id: str) -> str:
        return self.catalog.task_catalog.create_track(event_id, owner, TrackInput(title='Реверс')).track_id

    def task(self, owner: str, event_id: str, track_id: str, title: str, *, rule: str = 'at_start',
             opens_at: datetime | None = None, prerequisite: str | None = None, task_id: str | None = None) -> str:
        data = TaskWrite(track_id=track_id, title=title, statement=f'Умова {title}', checker_type='exact_flag_v1',
                         checker_version='1', checker_config=CheckerInput(expected_answer=f'flag-{title}'),
                         scoring_config=DEFAULT_SCORING, unlock_rule=rule, opens_at=opens_at,
                         prerequisite_task_id=prerequisite)
        return self.catalog.task_catalog.save_task(event_id, owner, data, task_id).task_id

    def join(self, event_id: str, user_id: str, action: str = 'create_team', *, at: datetime,
             display_name: str | None = None, invite_code: str | None = None):
        return self.catalog.entry_service.register_entry(event_id, user_id, EntryRequest(
            action=action, display_name=display_name or ('Команда ' + user_id if action == 'create_team' else None),
            invite_code=invite_code), at=at)

    def audit(self, event_id: str) -> list[tuple[str, str, str]]:
        with connect() as tx:
            return tx.execute('''SELECT action, actor_id, request_id FROM audit_records WHERE event_id=%s
                                 ORDER BY occurred_at, audit_id''', (event_id,)).fetchall()


def make_stand() -> Stand:
    progress = FixtureProgressReader()
    catalog = build_catalog(progress_reader=progress, object_store=S3ObjectStore(), session_secret=b's' * 32)
    S3ObjectStore().ensure_bucket()
    return Stand(f'it-{uuid4().hex[:10]}-', catalog, progress, create_app(catalog))


@dataclass
class LiveEvent:
    """Опублікована командна подія, що триває: A зі старту, B після A, C через годину."""
    event_id: str
    owner: str
    start: datetime
    end: datetime
    tasks: dict[str, str]


def live_event(stand: Stand, *, members: dict[str, str]) -> LiveEvent:
    """members: user_label → назва команди; першим у команді створюється команда, решта приєднуються."""
    owner = stand.user('org', 'organizer')
    start, end = now() - timedelta(hours=1), now() + timedelta(days=1)
    event_id = stand.event(owner, start=start, end=end)
    track = stand.track(owner, event_id)
    a = stand.task(owner, event_id, track, 'A')
    b = stand.task(owner, event_id, track, 'B', rule='after_solve', prerequisite=a)
    c = stand.task(owner, event_id, track, 'C', rule='at_time', opens_at=now() + timedelta(hours=1))
    stand.catalog.event_service.publish_event(event_id, owner, at=start - timedelta(minutes=5))
    codes: dict[str, str] = {}
    for label, team in members.items():
        user_id = stand.user(label)
        if team in codes:
            stand.join(event_id, user_id, 'join_team', at=start - timedelta(minutes=1), invite_code=codes[team])
        else:
            codes[team] = stand.join(event_id, user_id, at=start - timedelta(minutes=1), display_name=team).invite_code
    return LiveEvent(event_id, owner, start, end, {'A': a, 'B': b, 'C': c})


def entry_of(event_id: str, user_id: str) -> str:
    with connect() as tx:
        return tx.execute('SELECT entry_id FROM memberships WHERE event_id=%s AND user_id=%s',
                          (event_id, user_id)).fetchone()[0]
