from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from competition_engine.config import Settings
from competition_engine.contracts.enums import IngressStatus, SubmissionStatus
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.models import IngressRunModel, SubmissionModel
from competition_engine.intake.repository import SubmissionRepository


@pytest.fixture
async def db_manager() -> DatabaseManager:
    import os
    from sqlalchemy import text

    db_url = os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://competition:competition@127.0.0.1:5433/competition_intake",
    )
    settings = Settings(DATABASE_URL=db_url, DB_POOL_SIZE=5)
    manager = DatabaseManager(settings=settings)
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


def _make_submission(
    submission_id: str,
    idempotency_key: str,
    received_at: datetime,
    ingress_id: str = "A",
    ingress_run_id: str = "run-A-1",
    fingerprint: bytes = b"fp-1",
    retry_at: datetime | None = None,
) -> SubmissionModel:
    return SubmissionModel(
        submission_id=submission_id,
        event_id="E1",
        task_id="T1",
        entry_id="G1",
        author_id="U1",
        idempotency_key=idempotency_key,
        fingerprint=fingerprint,
        received_at=received_at,
        ingress_id=ingress_id,
        ingress_run_id=ingress_run_id,
        checker_version="1.0.0",
        config_version=1,
        prepared_answer={
            "checker_type": "exact_flag_v1",
            "checker_version": "1.0.0",
            "key_version": "v1",
            "digest": "abc123",
        },
        status=SubmissionStatus.PENDING.value,
        retry_count=0,
        retry_at=retry_at,
    )


@pytest.mark.asyncio
async def test_concurrent_duplicate_insert_race_condition(db_manager: DatabaseManager) -> None:
    repo = SubmissionRepository()
    now = datetime(2026, 12, 1, 18, 5, 0, tzinfo=timezone.utc)

    async with db_manager.transaction() as tx:
        await repo.insert_ingress_run(
            IngressRunModel(
                ingress_run_id="run-A-1",
                event_id="E1",
                ingress_id="A",
                status=IngressStatus.ACCEPTING.value,
                started_at=now,
            ),
            tx,
        )
        await repo.insert_ingress_run(
            IngressRunModel(
                ingress_run_id="run-B-1",
                event_id="E1",
                ingress_id="B",
                status=IngressStatus.ACCEPTING.value,
                started_at=now,
            ),
            tx,
        )

    async def attempt_insert(sub_id: str, ingress_id: str, run_id: str) -> tuple[str, bool]:
        async with db_manager.transaction() as tx:
            sub = _make_submission(
                submission_id=sub_id,
                idempotency_key="idem-race-1",
                received_at=now,
                ingress_id=ingress_id,
                ingress_run_id=run_id,
            )
            winning, created = await repo.insert_submission(sub, tx)
            return winning.submission_id, created

    res1, res2 = await asyncio.gather(
        attempt_insert("S-node-A", "A", "run-A-1"),
        attempt_insert("S-node-B", "B", "run-B-1"),
    )

    # Рівно один вузол створив запис, інший повернув переможний запис
    created_flags = [res1[1], res2[1]]
    assert sorted(created_flags) == [False, True]
    assert res1[0] == res2[0]


@pytest.mark.asyncio
async def test_claim_pending_skip_locked_and_retry_schedule(db_manager: DatabaseManager) -> None:
    repo = SubmissionRepository()
    base_time = datetime(2026, 12, 1, 18, 10, 0, tzinfo=timezone.utc)

    async with db_manager.transaction() as tx:
        await repo.insert_ingress_run(
            IngressRunModel(
                ingress_run_id="run-A-1",
                event_id="E1",
                ingress_id="A",
                status=IngressStatus.ACCEPTING.value,
                started_at=base_time,
            ),
            tx,
        )
        # S1 - готовий зараз
        await repo.insert_submission(
            _make_submission("S1", "k1", base_time),
            tx,
        )
        # S2 - готовий зараз, але пізніший
        await repo.insert_submission(
            _make_submission("S2", "k2", base_time + timedelta(seconds=1)),
            tx,
        )
        # S3 - відкладений повтор на +30 секунд (не повинен потрапити у вибірку зараз)
        await repo.insert_submission(
            _make_submission(
                "S3",
                "k3",
                base_time - timedelta(seconds=5),
                retry_at=base_time + timedelta(seconds=30),
            ),
            tx,
        )

    # Два воркери одночасно забирають по 1 запису через SKIP LOCKED
    async with db_manager.transaction() as tx1, db_manager.transaction() as tx2:
        batch1 = await repo.claim_pending(batch_size=1, tx=tx1, now=base_time + timedelta(seconds=2))
        batch2 = await repo.claim_pending(batch_size=1, tx=tx2, now=base_time + timedelta(seconds=2))

        assert [s.submission_id for s in batch1] == ["S1"]
        assert [s.submission_id for s in batch2] == ["S2"]