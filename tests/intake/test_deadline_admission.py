"""Повне тіло, а не швидкість автентифікації чи COMMIT, визначає дедлайн."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, text

from competition_engine.config import Settings
from competition_engine.integrated.lifecycle import LifecycleTicker
from competition_engine.intake import ingress
from competition_engine.intake.api import FixtureSessionResolver, create_intake_app
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.repository import SubmissionRepository
from tests.doubles import FixtureCatalogAccess, build_default_contract_fixture


@dataclass
class Gate:
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)

    async def pause(self):
        self.entered.set()
        await self.release.wait()


@pytest.fixture
async def db():
    manager = DatabaseManager(Settings(DEPLOYMENT_PROFILE='intake', INGRESS_ID='A', DB_POOL_SIZE=3))
    schema = 'deadline_' + uuid4().hex

    @event.listens_for(manager.engine.sync_engine, 'do_connect')
    def set_schema(dialect, conn_rec, cargs, cparams):
        cparams.setdefault('server_settings', {})['search_path'] = schema

    try:
        if not await manager.check_connectivity():
            pytest.skip('Потрібен доступний PostgreSQL у DATABASE_URL')
        async with manager.engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA {schema}'))
        try:
            await manager.apply_migrations('db/migrations/intake')
            async with manager.engine.begin() as conn:
                await conn.execute(text('''CREATE TABLE events (event_id text COLLATE "C" PRIMARY KEY,
                    state text NOT NULL, start_at timestamptz NOT NULL, end_at timestamptz NOT NULL)'''))
                await conn.execute(text('''CREATE TABLE tasks (task_id text COLLATE "C" PRIMARY KEY,
                    event_id text COLLATE "C" NOT NULL REFERENCES events)'''))
            yield manager
        finally:
            async with manager.engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA {schema} CASCADE'))
    finally:
        await manager.dispose()


@dataclass
class Stand:
    client: httpx.AsyncClient
    db: DatabaseManager
    ticker: LifecycleTicker
    auth: dict[str, Gate]
    inserts: dict[str, Gate]
    clock: type[datetime]
    end_at: datetime

    async def submit(self, key, answer='прапор'):
        return await self.client.post('/tasks/T1/submissions', headers={'Idempotency-Key': key}, json={'answer': answer})

    async def runs(self):
        async with self.db.transaction() as tx:
            rows = await tx.session.execute(text('SELECT event_id, status FROM ingress_runs ORDER BY event_id'))
            return [tuple(row) for row in rows]

    async def submissions(self):
        async with self.db.transaction() as tx:
            return await tx.session.scalar(text('SELECT count(*) FROM submissions'))


@pytest.fixture
async def stand(db, monkeypatch):
    # Годинник БД вже за межами grace. Керуємо лише локальним серверним годинником API,
    # без sleep і без передавання дати у POST, та запускаємо справжні SQL-такти вручну.
    async with db.transaction() as tx:
        end = await tx.session.scalar(text("SELECT clock_timestamp() - interval '1 minute'"))
        start = end - timedelta(hours=1)
        await tx.session.execute(text("INSERT INTO events VALUES (:id, 'live', :s, :e)"),
                                 [{'id': id_, 's': start, 'e': end} for id_ in ('E1', 'E2')])
        await tx.session.execute(text("INSERT INTO tasks VALUES ('T1', 'E1'), ('T9', 'E2')"))

    class Clock(datetime):
        current = end - timedelta(microseconds=1)

        @classmethod
        def now(cls, tz):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(ingress, 'datetime', Clock)
    data = build_default_contract_fixture()
    data['event'].update(start_at=start.isoformat(), end_at=end.isoformat())
    auth, inserts = {}, {}

    class Sessions(FixtureSessionResolver):
        async def resolve_session(self, request):
            if gate := auth.get(request.headers.get('Idempotency-Key')):
                await gate.pause()
            return await super().resolve_session(request)

    class Repository(SubmissionRepository):
        async def insert_submission(self, submission, tx):
            result = await super().insert_submission(submission, tx)
            if gate := inserts.get(submission.idempotency_key):
                await gate.pause()  # INSERT відбувся, але транзакція ще не повернулася до COMMIT
            return result

    app = create_intake_app(settings=db.settings, db_manager=db, catalog_access=FixtureCatalogAccess(data),
                            session_resolver=Sessions(), repo=Repository(), run_migrations_on_startup=False)
    ticker = LifecycleTicker(db, app.state.ingress_tracker, 'A', drain_grace_s=2)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://node',
                                 headers={'X-User-Id': 'U1'}) as client:
        yield Stand(client, db, ticker, auth, inserts, Clock, end)


@pytest.mark.asyncio
async def test_pre_deadline_http_survives_drain_before_first_run(stand):
    s = stand
    timely_at = s.clock.current
    early = s.auth['early'] = Gate()
    commit = s.inserts['early'] = Gate()
    late = s.auth['late'] = Gate()
    partial = Gate()

    async def slow_body():
        yield b'{"answer":'
        await partial.pause()
        yield b'"slow"}'

    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        slow = group.create_task(s.client.post('/tasks/T1/submissions', content=slow_body(), headers={
            'Content-Type': 'application/json', 'Idempotency-Key': 'slow'}))
        timely = group.create_task(s.submit('early'))
        await partial.entered.wait()
        await early.entered.wait()
        assert await s.runs() == []

        s.clock.current = s.end_at  # рівно end_at уже поза вікном
        after = group.create_task(s.submit('late'))
        await late.entered.wait()
        s.clock.current += timedelta(seconds=3)
        await s.ticker.tick()
        assert await s.runs() == [('E1', 'accepting'), ('E2', 'drained')]

        early.release.set()
        await commit.entered.wait()
        await s.ticker.tick()
        assert await s.runs() == [('E1', 'accepting'), ('E2', 'drained')]
        assert await s.submissions() == 0
        commit.release.set()
        response = await timely
        assert response.status_code == 202, response.text
        receipt = response.json()
        assert datetime.fromisoformat(receipt['received_at']) == timely_at

        # Запізнілий запит уже в автентифікації, інший ще передає тіло: обидва не тримають бар'єр.
        await s.ticker.tick()
        assert await s.runs() == [('E1', 'drained'), ('E2', 'drained')]
        late.release.set()
        partial.release.set()
        for rejected in (await after, await slow):
            assert rejected.status_code == 409, rejected.text
            assert rejected.json()['reason_code'] == 'event_closed'

    replay = await s.submit('early')
    assert replay.status_code == 200 and replay.json() == receipt
    conflict = await s.submit('early', 'інша відповідь')
    assert conflict.status_code == 409 and conflict.json()['reason_code'] == 'key_conflict'
    assert await s.submissions() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['auth', 'inserts'])
async def test_cancelled_http_releases_only_its_ticket(stand, phase):
    s = stand
    cancelled_gate = getattr(s, phase)['cancel'] = Gate()
    survivor_gate = s.auth['survive'] = Gate()
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        cancelled = group.create_task(s.submit('cancel'))
        survivor = group.create_task(s.submit('survive'))
        await cancelled_gate.entered.wait()
        await survivor_gate.entered.wait()  # однакові task_id й received_at, але два різні запити
        s.clock.current = s.end_at + timedelta(seconds=3)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        await s.ticker.tick()
        assert await s.runs() == [('E1', 'accepting'), ('E2', 'drained')]
        assert await s.submissions() == 0
        survivor_gate.release.set()
        assert (await survivor).status_code == 202
        await s.ticker.tick()
        assert await s.runs() == [('E1', 'drained'), ('E2', 'drained')]
        assert await s.submissions() == 1
