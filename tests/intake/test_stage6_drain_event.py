"""Бар'єр фіналізації: допуск, COMMIT і завершення власних запусків вузла."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from competition_engine.config import Settings
from competition_engine.contracts.enums import ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.intake.api import create_intake_app
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.ingress import IngressTracker
from competition_engine.intake.models import IngressRunModel
from competition_engine.integrated.lifecycle import IntegratedSubmissionRepository
from competition_engine.integrated.recovery import IngressOwnership

EVENT = "E-drain-event"


@pytest.fixture
async def db_manager() -> DatabaseManager:
    db_url = os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://competition:competition@127.0.0.1:5433/competition_intake",
    )
    manager = DatabaseManager(settings=Settings(DATABASE_URL=db_url, DB_POOL_SIZE=5))
    try:
        async with manager.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        await manager.dispose()
        pytest.skip(f"PostgreSQL unavailable ({db_url}): {exc}")

    await manager.apply_migrations("db/migrations/intake")
    async with manager.transaction() as tx:
        await tx.session.execute(text("TRUNCATE TABLE submissions, ingress_runs CASCADE"))
    yield manager
    await manager.dispose()


async def _runs(db: DatabaseManager) -> list[tuple[str, str, bool]]:
    async with db.transaction() as tx:
        rows = await tx.session.execute(
            text("SELECT ingress_run_id, status, drained_at IS NOT NULL FROM ingress_runs WHERE event_id = :e"),
            {"e": EVENT},
        )
        return [tuple(row) for row in rows]


@pytest.mark.asyncio
async def test_drain_event_closes_admission_without_opening_a_new_run(db_manager: DatabaseManager) -> None:
    tracker = IngressTracker(db_manager=db_manager)
    run_id = await tracker.ensure_run_for_event(event_id=EVENT, ingress_id="A")
    assert await tracker.ensure_run_for_event(event_id=EVENT, ingress_id="A") == run_id

    assert await tracker.drain_event(EVENT) == [run_id]
    assert await _runs(db_manager) == [(run_id, "drained", True)]

    with pytest.raises(CompetitionError) as closed:
        await tracker.ensure_run_for_event(event_id=EVENT, ingress_id="A")
    assert closed.value.reason_code == ReasonCode.SERVICE_UNAVAILABLE
    with pytest.raises(CompetitionError) as exc_info:
        async with tracker.track_inflight(run_id):
            pass
    assert exc_info.value.reason_code == ReasonCode.SERVICE_UNAVAILABLE

    assert await tracker.drain_event(EVENT) == []
    assert await _runs(db_manager) == [(run_id, "drained", True)]


@pytest.mark.asyncio
async def test_drain_event_without_runs_of_this_process_changes_nothing(db_manager: DatabaseManager) -> None:
    # Запуск попереднього процесу вузла (наприклад, після аварії) цей процес не підтверджує.
    stale = await IngressTracker(db_manager=db_manager).start_run(event_id=EVENT, ingress_id="A")
    tracker = IngressTracker(db_manager=db_manager)
    assert await tracker.drain_event(EVENT) == []
    await tracker.drain_run(stale.ingress_run_id)
    with pytest.raises(CompetitionError):
        async with tracker.track_inflight(stale.ingress_run_id):
            pytest.fail("Не можна допускати новий запис під запуском іншого процесу")
    with pytest.raises(CompetitionError):
        await tracker.ensure_run_for_event(EVENT, "A")
    await tracker.shutdown()
    assert await _runs(db_manager) == [(stale.ingress_run_id, "accepting", False)]


@pytest.mark.asyncio
async def test_concurrent_first_requests_and_drain_share_one_run(db_manager: DatabaseManager) -> None:
    tracker = IngressTracker(db_manager)
    # Ставимо обидва перші запити та drain у чергу одного блокування в заданому порядку.
    async with tracker._lock:
        first = asyncio.create_task(tracker.ensure_run_for_event(EVENT, "A"))
        second = asyncio.create_task(tracker.ensure_run_for_event(EVENT, "A"))
        drain = asyncio.create_task(tracker.drain_event(EVENT))
        await asyncio.sleep(0)
    a, b, drained = await asyncio.gather(first, second, drain)
    assert a == b
    assert drained == [a]
    assert await _runs(db_manager) == [(a, "drained", True)]


@pytest.mark.asyncio
async def test_orderly_lifespan_waits_for_commit_without_admitting_or_adopting_runs(db_manager: DatabaseManager) -> None:
    stale = await IngressTracker(db_manager).start_run(EVENT, "A")
    app = create_intake_app(settings=db_manager.settings, db_manager=db_manager, run_migrations_on_startup=False)
    tracker = app.state.ingress_tracker
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    run = await tracker.ensure_run_for_event(EVENT, "A")
    another = await tracker.start_run(EVENT, "A")
    count = text("SELECT count(*) FROM submissions WHERE ingress_run_id = :r")
    async with tracker.track_inflight(run):
        async with db_manager.transaction() as tx:
            await tx.session.execute(text("""
                INSERT INTO submissions
                    (submission_id, event_id, task_id, entry_id, author_id, idempotency_key, fingerprint,
                     received_at, ingress_id, ingress_run_id, checker_version, config_version, prepared_answer, status)
                VALUES ('S1', :e, 'T1', 'G1', 'U1', 'k', 'f', now(), 'A', :r, '1', 1, '{}', 'pending')
            """), {"e": EVENT, "r": run})
            shutdown = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.sleep(0)
            with pytest.raises(CompetitionError):
                await tracker.ensure_run_for_event("never-opened", "A")
            with pytest.raises(CompetitionError):
                async with tracker.track_inflight(another.ingress_run_id):
                    pytest.fail("Допуск має бути закритим одночасно для всіх запусків")
            assert not shutdown.done()
            assert (run, "draining", False) in await _runs(db_manager)
            async with db_manager.transaction() as reader:
                assert await reader.session.scalar(count, {"r": run}) == 0
    await asyncio.wait_for(shutdown, timeout=5)

    assert set(await _runs(db_manager)) == {
        (run, "drained", True), (another.ingress_run_id, "drained", True), (stale.ingress_run_id, "accepting", False),
    }
    async with db_manager.transaction() as reader:
        assert await reader.session.scalar(count, {"r": run}) == 1
    restarted = IngressTracker(db_manager)
    new_run = await restarted.ensure_run_for_event(EVENT, "A")
    assert (new_run, "accepting", False) in await _runs(db_manager)


@pytest.mark.asyncio
async def test_restarted_node_cannot_register_after_final_snapshot(db_manager: DatabaseManager) -> None:
    repo = IntegratedSubmissionRepository(IngressOwnership(db_manager, "A"))
    async with db_manager.transaction() as tx:
        # Локальна таблиця лише цієї транзакції; автономний профіль intake не має каталогу.
        await tx.session.execute(text("CREATE TEMP TABLE events (event_id text PRIMARY KEY, state text) ON COMMIT DROP"))
        await tx.session.execute(text("INSERT INTO events VALUES (:e, 'finished')"), {"e": EVENT})
        run = IngressRunModel(ingress_run_id="late", event_id=EVENT, ingress_id="A", status="accepting",
                              started_at=datetime.now(timezone.utc))
        with pytest.raises(CompetitionError) as closed:
            await repo.insert_ingress_run(run, tx)
        assert closed.value.reason_code == ReasonCode.EVENT_CLOSED
    assert await _runs(db_manager) == []


@pytest.mark.asyncio
async def test_aborted_lifespan_does_not_acknowledge_drain(db_manager: DatabaseManager) -> None:
    app = create_intake_app(settings=db_manager.settings, db_manager=db_manager, run_migrations_on_startup=False)
    with pytest.raises(asyncio.CancelledError):
        async with app.router.lifespan_context(app):
            run = await app.state.ingress_tracker.ensure_run_for_event(EVENT, "A")
            raise asyncio.CancelledError()
    assert await _runs(db_manager) == [(run, "accepting", False)]
