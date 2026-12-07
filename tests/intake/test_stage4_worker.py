from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from competition_engine.config import Settings
from competition_engine.contracts.enums import AccessStatus, ReasonCode, SubmissionStatus
from competition_engine.contracts.errors import CompetitionError
from competition_engine.contracts.models import StoredTaskConfig
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.ingress import IngressTracker
from competition_engine.intake.repository import SubmissionRepository
from competition_engine.intake.submissions import SubmissionService
from competition_engine.intake.worker import VerificationWorker
from competition_engine.modules.ctf.checker import ExactFlagChecker
from competition_engine.modules.ctf.module import CtfModule
from tests.doubles import (
    FixtureCatalogAccess,
    FixtureProgressReader,
    FixtureTaskConfigReader,
    InMemoryAuditWriter,
    RecordingFactSink,
    build_default_contract_fixture,
)


@pytest.fixture
async def worker_env():
    db_url = os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://competition:competition@127.0.0.1:5433/competition_intake",
    )
    settings = Settings(
        DATABASE_URL=db_url,
        DB_POOL_SIZE=5,
        FLAG_HMAC_KEY="test-flag-hmac-key-12345",
        FLAG_HMAC_KEY_VERSION="v1",
        REQUEST_HMAC_KEY="test-request-hmac-key-12345",
        WORKER_BATCH_SIZE=16,
        WORKER_MAX_RETRIES=2,
    )
    db = DatabaseManager(settings=settings)
    try:
        async with db.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        await db.dispose()
        pytest.skip(f"PostgreSQL unavailable ({db_url}): {exc}")

    await db.apply_migrations("db/migrations/intake")
    async with db.transaction() as tx:
        await tx.session.execute(text("TRUNCATE TABLE submissions, ingress_runs CASCADE"))

    fixture = build_default_contract_fixture()
    progress = FixtureProgressReader()
    catalog = FixtureCatalogAccess(fixture=fixture, progress_reader=progress)
    config_reader = FixtureTaskConfigReader(
        fixture=fixture,
        hmac_key=settings.flag_hmac_key,
        key_version=settings.flag_hmac_key_version,
    )
    fact_sink = RecordingFactSink(progress_reader=progress)
    checker = ExactFlagChecker(settings=settings)
    module = CtfModule(checker=checker)
    repo = SubmissionRepository()
    tracker = IngressTracker(db_manager=db, repo=repo)
    audit = InMemoryAuditWriter()

    run_a = await tracker.start_run(event_id="E1", ingress_id="A", ingress_run_id="run-A-1")
    run_b = await tracker.start_run(event_id="E1", ingress_id="B", ingress_run_id="run-B-1")

    service = SubmissionService(
        db_manager=db,
        catalog_access=catalog,
        task_config_reader=config_reader,
        repo=repo,
        module=module,
        ingress_tracker=tracker,
        audit_writer=audit,
        settings=settings,
    )
    worker = VerificationWorker(
        db_manager=db,
        task_config_reader=config_reader,
        checked_fact_sink=fact_sink,
        repo=repo,
        module=module,
        settings=settings,
        base_retry_delay_seconds=0.0,
    )

    yield {
        "db": db,
        "settings": settings,
        "service": service,
        "worker": worker,
        "repo": repo,
        "catalog": catalog,
        "config_reader": config_reader,
        "fact_sink": fact_sink,
        "module": module,
        "audit": audit,
        "run_a": run_a.ingress_run_id,
        "run_b": run_b.ingress_run_id,
    }

    await db.dispose()


@pytest.mark.asyncio
async def test_specification_chain_s2_s1_s3_s4_s5_and_t05(worker_env) -> None:
    svc: SubmissionService = worker_env["service"]
    worker: VerificationWorker = worker_env["worker"]
    fact_sink: RecordingFactSink = worker_env["fact_sink"]
    catalog: FixtureCatalogAccess = worker_env["catalog"]
    run_a: str = worker_env["run_a"]
    run_b: str = worker_env["run_b"]

    valid_flag = "CTF{reverse_alpha_1}"
    wrong_flag = "CTF{wrong_answer}"

    # 1. S2 (команда G2, гравець U2) прийнято о 18:01:00 на вузлі B і одразу оброблено
    s2 = await svc.accept_submission(
        "T1",
        "U2",
        valid_flag,
        "key-s2",
        datetime(2026, 12, 1, 18, 1, 0, tzinfo=timezone.utc),
        "B",
        run_b,
    )
    assert await worker.run_batch(batch_size=10) == 1
    assert (await svc.get_submission(s2.id, "U2")).status == SubmissionStatus.CORRECT

    # Після підтвердження S2 для G2 відкривається залежне завдання T2 (навіть без рейтингу)
    ctx_t2 = await catalog.resolve_access(
        "T2",
        "U3",
        datetime(2026, 12, 1, 18, 1, 5, tzinfo=timezone.utc),
    )
    assert ctx_t2.access_status == AccessStatus.OPEN

    # 2. S1 (команда G1, гравець U1) мала раніший час 18:00:30 на вузлі A, але дійшла пізніше
    s1 = await svc.accept_submission(
        "T1",
        "U1",
        valid_flag,
        "key-s1",
        datetime(2026, 12, 1, 18, 0, 30, tzinfo=timezone.utc),
        "A",
        run_a,
    )
    assert await worker.run_batch(batch_size=10) == 1
    assert (await svc.get_submission(s1.id, "U1")).status == SubmissionStatus.CORRECT

    # 3. S3 (напарник U3 з команди G2) здає той самий правильний прапор -> already_solved
    s3 = await svc.accept_submission(
        "T1",
        "U3",
        valid_flag,
        "key-s3",
        datetime(2026, 12, 1, 18, 2, 0, tzinfo=timezone.utc),
        "A",
        run_a,
    )
    assert await worker.run_batch(batch_size=10) == 1
    assert (await svc.get_submission(s3.id, "U3")).status == SubmissionStatus.ALREADY_SOLVED

    # 4. S4 (команда G3, гравець U4) здає хибну відповідь -> incorrect
    s4 = await svc.accept_submission(
        "T1",
        "U4",
        wrong_flag,
        "key-s4",
        datetime(2026, 12, 1, 18, 2, 30, tzinfo=timezone.utc),
        "B",
        run_b,
    )
    assert await worker.run_batch(batch_size=10) == 1
    assert (await svc.get_submission(s4.id, "U4")).status == SubmissionStatus.INCORRECT

    # 5. S5 (команда G3, гравець U4) здає правильну відповідь -> correct (3-й унікальний розв'язок)
    s5 = await svc.accept_submission(
        "T1",
        "U4",
        valid_flag,
        "key-s5",
        datetime(2026, 12, 1, 18, 3, 0, tzinfo=timezone.utc),
        "A",
        run_a,
    )
    assert await worker.run_batch(batch_size=10) == 1
    assert (await svc.get_submission(s5.id, "U4")).status == SubmissionStatus.CORRECT

    # Підсумкова перевірка фактів, переданих у залік
    assert len(fact_sink.facts) == 5
    assert [f.submission_id for f in fact_sink.facts] == [s2.id, s1.id, s3.id, s4.id, s5.id]
    assert fact_sink._solves_by_task["T1"] == {"G1", "G2", "G3"}
    # Переможець (first blood) перейшов від G2 до G1
    assert fact_sink._winner_by_task["T1"][1] == "G1"


class FlakyConfigReader:
    """Імітує тимчасовий збій під час читання конфігурації у воркері."""

    def __init__(self, delegate: FixtureTaskConfigReader, fail_times: int) -> None:
        self._delegate = delegate
        self.remaining_failures = fail_times

    async def get_config(self, task_id: str, config_version: int) -> StoredTaskConfig:
        if self.remaining_failures > 0:
            self.remaining_failures -= 1
            raise RuntimeError("Transient config backend timeout")
        return await self._delegate.get_config(task_id, config_version)


@pytest.mark.asyncio
async def test_worker_retries_processing_error_and_requeue(worker_env) -> None:
    db: DatabaseManager = worker_env["db"]
    settings: Settings = worker_env["settings"]
    svc: SubmissionService = worker_env["service"]
    repo: SubmissionRepository = worker_env["repo"]
    fact_sink: RecordingFactSink = worker_env["fact_sink"]
    module: CtfModule = worker_env["module"]
    audit: InMemoryAuditWriter = worker_env["audit"]
    run_a: str = worker_env["run_a"]

    # Конфіг-рідер впаде 2 рази (рівно WORKER_MAX_RETRIES=2)
    flaky_reader = FlakyConfigReader(worker_env["config_reader"], fail_times=2)
    flaky_worker = VerificationWorker(
        db_manager=db,
        task_config_reader=flaky_reader,
        checked_fact_sink=fact_sink,
        repo=repo,
        module=module,
        settings=settings,
        base_retry_delay_seconds=0.0,
    )

    sub = await svc.accept_submission(
        "T1",
        "U1",
        "CTF{reverse_alpha_1}",
        "key-flaky",
        datetime(2026, 12, 1, 18, 10, 0, tzinfo=timezone.utc),
        "A",
        run_a,
    )

    # Перший прогін: збій -> залишається pending, retry_count = 1
    assert await flaky_worker.run_batch(batch_size=10) == 1
    view_after_1 = await svc.get_submission(sub.id, "U1")
    assert view_after_1.status == SubmissionStatus.PENDING

    # Другий прогін: досягнуто ліміт 2 -> переходить у processing_error
    assert await flaky_worker.run_batch(batch_size=10) == 1
    view_after_2 = await svc.get_submission(sub.id, "U1")
    assert view_after_2.status == SubmissionStatus.PROCESSING_ERROR

    monitor = await svc.get_event_monitor("E1")
    assert monitor.processing_error_count == 1
    assert monitor.pending_count == 0

    # Службовий requeue організатором повертає спробу в pending з аудитом
    requeued = await svc.requeue_submission(sub.id, owner_id="ORG1", request_id="req-requeue-1")
    assert requeued.status == SubmissionStatus.PENDING
    assert len(audit.records) == 1
    assert audit.records[0]["action"] == "attempt_requeued"

    # Третій прогін: збоїв більше немає -> успішно зараховано
    assert await flaky_worker.run_batch(batch_size=10) == 1
    final_view = await svc.get_submission(sub.id, "U1")
    assert final_view.status == SubmissionStatus.CORRECT


@pytest.mark.asyncio
async def test_worker_crash_recovery_t09(worker_env) -> None:
    db: DatabaseManager = worker_env["db"]
    svc: SubmissionService = worker_env["service"]
    worker: VerificationWorker = worker_env["worker"]
    repo: SubmissionRepository = worker_env["repo"]
    run_a: str = worker_env["run_a"]

    sub = await svc.accept_submission(
        "T1",
        "U1",
        "CTF{reverse_alpha_1}",
        "key-crash",
        datetime(2026, 12, 1, 18, 12, 0, tzinfo=timezone.utc),
        "A",
        run_a,
    )

    # Імітуємо падіння воркера після захоплення запису до COMMIT
    with pytest.raises(RuntimeError, match="Simulated worker crash"):
        async with db.transaction() as tx:
            claimed = await repo.claim_pending(batch_size=1, tx=tx)
            assert [c.submission_id for c in claimed] == [sub.id]
            raise RuntimeError("Simulated worker crash")

    # Новий запуск воркера підхоплює відкочений запис і успішно завершує перевірку
    assert await worker.run_batch(batch_size=10) == 1
    assert (await svc.get_submission(sub.id, "U1")).status == SubmissionStatus.CORRECT