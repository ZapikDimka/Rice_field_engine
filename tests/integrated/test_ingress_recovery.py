"""Звірка на справжньому PostgreSQL: окрема схема й ідентифікатори, без зупинки робочих API.

Потрібен DATABASE_URL, права створити схему і завершити власну сесію. Redis/S3 не викликаються.
"""
from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import event, text

from competition_engine.catalog.db import libpq_url
from competition_engine.config import Settings
from competition_engine.contracts.enums import IngressStatus, ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.ingress import IngressTracker
from competition_engine.intake.models import IngressRunModel, SubmissionModel
from competition_engine.integrated.app import create_app
from competition_engine.integrated.lifecycle import IntegratedSubmissionRepository
from competition_engine.integrated.recovery import IngressOwnership
from competition_engine.scoring.publisher import _BARRIER

MIGRATIONS = Path(__file__).resolve().parents[2] / 'db/migrations'
pytestmark = pytest.mark.skipif(not os.getenv('DATABASE_URL'), reason='потрібен DATABASE_URL на PostgreSQL')


def use_schema(manager, schema):
    @event.listens_for(manager.engine.sync_engine, 'connect')
    def set_path(dbapi, _record):
        dbapi.run_async(lambda driver: driver.execute(f'SET search_path TO "{schema}"'))


@pytest.fixture
async def stand():
    schema = 'recovery_' + uuid4().hex
    node = 'node-' + uuid4().hex
    url = libpq_url(os.environ['DATABASE_URL'])
    settings = Settings(DATABASE_URL=url.replace('postgresql://', 'postgresql+asyncpg://', 1),
                        DEPLOYMENT_PROFILE='integrated', INGRESS_ID=node)
    db = DatabaseManager(settings)
    use_schema(db, schema)
    with psycopg.connect(url, autocommit=True) as sql:
        sql.execute(f'CREATE SCHEMA "{schema}"')
        try:
            sql.execute(f'SET search_path TO "{schema}"')
            for module in ('catalog', 'intake', 'scoring'):
                for path in sorted((MIGRATIONS / module).glob('*.sql')):
                    sql.execute(path.read_text(encoding='utf-8'))
            sql.execute((MIGRATIONS / 'integrated/001_cross_module_keys.sql').read_text(encoding='utf-8'))
            sql.execute("INSERT INTO users(user_id,login,public_name,password_hash,role) "
                        "VALUES ('u','u','Учасник','x','organizer')")
            sql.execute("""INSERT INTO events(event_id,owner_id,title,timezone,start_at,end_at,mode,
                           module_key,module_version,state,published_at)
                           SELECT id,'u',id,'UTC',now()-interval '1 hour',now()+interval '1 hour',
                           'individual','ctf','1','live',now() FROM (VALUES ('e'),('legacy')) AS ids(id)""")
            sql.execute("INSERT INTO tracks(track_id,event_id,title) VALUES ('tr','e','Напрям')")
            sql.execute("""INSERT INTO tasks(task_id,event_id,track_id,title,unlock_rule,checker_type,checker_version,
                           checker_config_private,scoring_config) VALUES ('t','e','tr','Завдання','at_start',
                           'exact_flag_v1','1','{}','{}')""")
            sql.execute("INSERT INTO entries(entry_id,event_id,kind,display_name) VALUES ('g','e','individual','Гравець')")
            # Справжній рядок СТАРОЇ схеми, не вставка в обхід тригерів нової.
            sql.execute("INSERT INTO ingress_runs VALUES ('unknown','legacy',%s,'accepting',now(),NULL)", (node,))
            sql.execute((MIGRATIONS / 'integrated/002_ingress_ownership.sql').read_text(encoding='utf-8'))
            yield db, sql, node, schema
        finally:
            await db.dispose()
            sql.execute(f'DROP SCHEMA "{schema}" CASCADE')


def run_row(sql, run):
    return sql.execute('SELECT status, owner_epoch, recovered_by_epoch, drained_at FROM ingress_runs '
                       'WHERE ingress_run_id=%s', (run,)).fetchone()


def can_finalize(sql, event_id, *nodes):
    return sql.execute(_BARRIER, (list(nodes), event_id, event_id, event_id)).fetchone()[0]


def terminate_owner(sql, node):
    # Прибиваємо лише сесію, яка тримає ТОЧНИЙ ключ цього тесту, а не пул допущених транзакцій.
    assert sql.execute("""SELECT pg_terminate_backend(pid, 5000) FROM pg_locks
        WHERE locktype='advisory' AND objsubid=1 AND granted
          AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
          AND ((classid::bigint << 32) | objid::bigint) = hashtextextended('rice.ingress:' || %s, 0)""",
                       (node,)).fetchall() == [(True,)]


async def wait_for_blocker(sql, writer_pid):
    async with asyncio.timeout(5):
        while not sql.execute('SELECT EXISTS (SELECT FROM pg_stat_activity '
                              'WHERE %s = ANY(pg_blocking_pids(pid)))', (writer_pid,)).fetchone()[0]:
            await asyncio.sleep(0.01)


def attempt(node, run, key, status='pending'):
    return SubmissionModel(submission_id=key, idempotency_key=key, event_id='e', task_id='t', entry_id='g',
                           author_id='u', ingress_id=node, ingress_run_id=run, received_at=datetime.now(timezone.utc),
                           fingerprint=b'f', checker_version='1', config_version=1, prepared_answer={}, status=status)


async def test_duplicate_foreign_and_unattributed_upgrade_run(stand):
    db, sql, node, _ = stand
    old, foreign = IngressOwnership(db, node), IngressOwnership(db, node + '-other')
    old_tracker = IngressTracker(db, IntegratedSubmissionRepository(old))
    other_tracker = IngressTracker(db, IntegratedSubmissionRepository(foreign))
    async with foreign.hold():
        other = await other_tracker.ensure_run_for_event('e', foreign.ingress_id)
        async with old.hold():
            assert old.epoch == 1
            mine = await old_tracker.ensure_run_for_event('e', node)
            with pytest.raises(RuntimeError, match='активного власника'):
                async with IngressOwnership(db, node).hold():
                    pytest.fail('Два живі власники одного вузла')
            assert run_row(sql, mine) == ('accepting', 1, None, None)
        async with IngressOwnership(db, node).hold():
            status, epoch, successor, drained_at = run_row(sql, mine)
            assert (status, epoch, successor) == ('drained', 1, 2) and drained_at is not None
            assert run_row(sql, other) == ('accepting', 1, None, None)
            assert run_row(sql, 'unknown') == ('accepting', None, None, None)
            assert not can_finalize(sql, 'legacy', node)
            assert not can_finalize(sql, 'e', node, foreign.ingress_id)
        async with IngressOwnership(db, node).hold():
            assert run_row(sql, mine) == ('drained', 1, 2, drained_at)
            assert run_row(sql, 'unknown') == ('accepting', None, None, None)
        await other_tracker.shutdown()
        assert can_finalize(sql, 'e', node, foreign.ingress_id)
        assert not can_finalize(sql, 'e', node, foreign.ingress_id, 'відсутній')


@pytest.mark.parametrize('commit', [True, False], ids=['commit', 'rollback'])
async def test_takeover_waits_for_receipt_and_fences_late_writer(stand, commit):
    db, sql, node, _ = stand
    old, new = IngressOwnership(db, node), IngressOwnership(db, node)
    stale = IntegratedSubmissionRepository(old)
    tracker = IngressTracker(db, stale)
    async with old.hold(), AsyncExitStack() as replacement:
        run = await tracker.ensure_run_for_event('e', node)
        async with db.transaction() as tx:
            await stale.insert_submission(attempt(node, run, 'err', 'processing_error'), tx)
        async with db.transaction() as tx:
            pid = await tx.session.scalar(text('SELECT pg_backend_pid()'))
            await stale.insert_submission(attempt(node, run, 'spanning'), tx)
            terminate_owner(sql, node)
            takeover = asyncio.create_task(replacement.enter_async_context(new.hold()))
            await wait_for_blocker(sql, pid)
            assert not takeover.done() and run_row(sql, run)[0] == 'accepting'
            if not commit:
                await tx.rollback()
        await asyncio.wait_for(takeover, 5)
        assert run_row(sql, run)[:3] == ('drained', 1, 2)
        assert sql.execute('SELECT status FROM submissions WHERE submission_id=\'spanning\'').fetchall() == (
            [('pending',)] if commit else [])
        assert sql.execute("SELECT status FROM submissions WHERE submission_id='err'").fetchone() == ('processing_error',)
        assert not can_finalize(sql, 'e', node)
        sql.execute("UPDATE submissions SET status='incorrect' WHERE submission_id='err'")
        assert can_finalize(sql, 'e', node) == (not commit)

        new_run = await IngressTracker(db, IntegratedSubmissionRepository(new)).ensure_run_for_event('e', node)
        # Старий процес не може скористатися навіть відомим йому ID нового запуску.
        for target in (run, new_run):
            with pytest.raises(CompetitionError) as denied:
                async with db.transaction() as tx:
                    await stale.insert_submission(attempt(node, target, 'late'), tx)
            assert denied.value.reason_code == ReasonCode.SERVICE_UNAVAILABLE
        with pytest.raises(CompetitionError) as denied:
            await tracker.start_run('e', node)
        assert denied.value.reason_code == ReasonCode.SERVICE_UNAVAILABLE
        with pytest.raises(CompetitionError):
            async with db.transaction() as tx:
                await stale.update_ingress_run_status(run, IngressStatus.DRAINING, None, tx)
        with pytest.raises(CompetitionError):
            async with db.transaction() as tx:
                await stale.requeue_submission('err', tx)
        with pytest.raises(CompetitionError) as wrong_run:
            async with db.transaction() as tx:
                await IntegratedSubmissionRepository(new).insert_submission(attempt(node, run, 'late'), tx)
        assert wrong_run.value.reason_code == ReasonCode.SERVICE_UNAVAILABLE
        assert run_row(sql, run)[:3] == ('drained', 1, 2)
        assert not sql.execute("SELECT FROM submissions WHERE submission_id='late'").fetchall()


async def test_takeover_includes_previously_invisible_run_registration(stand):
    db, sql, node, _ = stand
    old, new = IngressOwnership(db, node), IngressOwnership(db, node)
    async with old.hold(), AsyncExitStack() as replacement:
        async with db.transaction() as tx:
            run = IngressRunModel(ingress_run_id='opening', ingress_id=node, event_id='e', status='accepting',
                                  started_at=datetime.now(timezone.utc))
            await IntegratedSubmissionRepository(old).insert_ingress_run(run, tx)
            assert run_row(sql, 'opening') is None
            pid = await tx.session.scalar(text('SELECT pg_backend_pid()'))
            terminate_owner(sql, node)
            takeover = asyncio.create_task(replacement.enter_async_context(new.hold()))
            await wait_for_blocker(sql, pid)
        await asyncio.wait_for(takeover, 5)
        assert run_row(sql, 'opening')[:3] == ('drained', 1, 2)


async def test_startup_reopens_drained_event_before_http(stand, monkeypatch):
    db, sql, node, schema = stand
    old = IngressOwnership(db, node)
    async with old.hold():
        tracker = IngressTracker(db, IntegratedSubmissionRepository(old))
        run = await tracker.ensure_run_for_event('e', node)
        await tracker.shutdown()
    assert run_row(sql, run)[:3] == ('drained', 1, None) and can_finalize(sql, 'e', node)
    for key, value in {'SESSION_SECRET': 's' * 32, 'S3_ACCESS_KEY': 'test', 'S3_SECRET_KEY': 'test',
                       'S3_ENDPOINT_INTERNAL': 'http://localhost:9000'}.items():
        monkeypatch.setenv(key, value)
    app = create_app(db.settings, start_ticker=False)
    use_schema(app.intake_app.state.db, schema)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://node') as http:
        assert (await http.get('/metrics')).status_code == 503
        async with app.lifespan():
            assert (await http.get('/metrics')).status_code == 200
            assert not can_finalize(sql, 'e', node)
            assert sql.execute("SELECT status,owner_epoch FROM ingress_runs WHERE event_id='e' ORDER BY owner_epoch"
                               ).fetchall() == [('drained', 1), ('accepting', 2)]
    assert can_finalize(sql, 'e', node) and not can_finalize(sql, 'legacy', node)
