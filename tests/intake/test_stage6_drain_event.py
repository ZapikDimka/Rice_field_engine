"""IngressTracker.drain_event: закриття приймання події на вузлі після дедлайну (профіль integrated)."""
from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from competition_engine.config import Settings
from competition_engine.contracts.enums import ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.ingress import IngressTracker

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

    # Запізнілий запит отримує закритий запуск, а не новий: нове подання відхиляє track_inflight.
    assert await tracker.ensure_run_for_event(event_id=EVENT, ingress_id="A") == run_id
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
    assert await IngressTracker(db_manager=db_manager).drain_event(EVENT) == []
    assert await _runs(db_manager) == [(stale.ingress_run_id, "accepting", False)]
