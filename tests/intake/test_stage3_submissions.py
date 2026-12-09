from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from competition_engine.config import Settings
from competition_engine.contracts.enums import ReasonCode, SubmissionStatus
from competition_engine.contracts.errors import CompetitionError
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.ingress import IngressTracker
from competition_engine.intake.repository import SubmissionRepository
from competition_engine.intake.submissions import SubmissionService
from competition_engine.modules.ctf.checker import ExactFlagChecker
from competition_engine.modules.ctf.module import CtfModule
from tests.doubles import (
    FixtureCatalogAccess,
    FixtureProgressReader,
    FixtureTaskConfigReader,
    InMemoryAuditWriter,
    build_default_contract_fixture,
)


@pytest.fixture
async def intake_env():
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
    checker = ExactFlagChecker(settings=settings)
    module = CtfModule(checker=checker)
    repo = SubmissionRepository()
    tracker = IngressTracker(db_manager=db, repo=repo)
    audit = InMemoryAuditWriter()

    run_a = await tracker.start_run(event_id="E1", ingress_id="A", ingress_run_id="run-A-1")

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

    yield {
        "db": db,
        "service": service,
        "progress": progress,
        "tracker": tracker,
        "run_id": run_a.ingress_run_id,
    }

    await db.dispose()


@pytest.mark.asyncio
async def test_deadline_boundaries_t04(intake_env) -> None:
    svc: SubmissionService = intake_env["service"]
    run_id: str = intake_env["run_id"]

    # Вікно E1: [2026-12-01T18:00:00Z, 2026-12-01T20:00:00Z)
    before_start = datetime(2026, 12, 1, 17, 59, 59, 999000, tzinfo=timezone.utc)
    exact_start = datetime(2026, 12, 1, 18, 0, 0, 0, tzinfo=timezone.utc)
    just_before_end = datetime(2026, 12, 1, 19, 59, 59, 900000, tzinfo=timezone.utc)
    exact_end = datetime(2026, 12, 1, 20, 0, 0, 0, tzinfo=timezone.utc)

    # 1. До старту -> 409 event_not_open
    with pytest.raises(CompetitionError) as exc_before:
        await svc.accept_submission("T1", "U1", "CTF{reverse_alpha_1}", "k-before", before_start, "A", run_id)
    assert exc_before.value.reason_code == ReasonCode.EVENT_NOT_OPEN

    # 2. Рівно на старті (включно) -> 202 pending
    r_start, created_start = await svc.accept_submission_with_outcome(
        "T1", "U1", "CTF{reverse_alpha_1}", "k-start", exact_start, "A", run_id
    )
    assert created_start is True
    assert r_start.status == SubmissionStatus.PENDING

    # 3. За 100 мс до фінішу -> 202 pending
    r_end_ok, created_end = await svc.accept_submission_with_outcome(
        "T1", "U1", "CTF{reverse_alpha_1}", "k-before-end", just_before_end, "A", run_id
    )
    assert created_end is True
    assert r_end_ok.status == SubmissionStatus.PENDING

    # 4. Рівно на фініші (виключно) -> 409 event_closed
    with pytest.raises(CompetitionError) as exc_end:
        await svc.accept_submission("T1", "U1", "CTF{reverse_alpha_1}", "k-exact-end", exact_end, "A", run_id)
    assert exc_end.value.reason_code == ReasonCode.EVENT_CLOSED


@pytest.mark.asyncio
async def test_idempotency_after_deadline_and_key_conflict_t08(intake_env) -> None:
    svc: SubmissionService = intake_env["service"]
    run_id: str = intake_env["run_id"]

    in_window = datetime(2026, 12, 1, 19, 59, 50, tzinfo=timezone.utc)
    after_deadline = datetime(2026, 12, 1, 20, 5, 0, tzinfo=timezone.utc)

    # Перше подання до дедлайну
    first_receipt, created1 = await svc.accept_submission_with_outcome(
        "T1", "U1", "CTF{reverse_alpha_1}", "idem-key-1", in_window, "A"
    )
    assert created1 is True
    await intake_env["tracker"].shutdown()

    # Повторний запит із тим самим ключем та вмістом ПІСЛЯ дедлайну -> повертає ту саму квитанцію (created=False -> HTTP 200)
    retry_receipt, created2 = await svc.accept_submission_with_outcome(
        "T1", "U1", "CTF{reverse_alpha_1}", "idem-key-1", after_deadline, "B"
    )
    assert created2 is False
    assert retry_receipt.id == first_receipt.id
    assert retry_receipt.received_at == first_receipt.received_at

    # Повтор із тим самим ключем, але зміненим вмістом (навіть пробіл) -> 409 key_conflict
    with pytest.raises(CompetitionError) as exc_conflict:
        await svc.accept_submission(
            "T1", "U1", "CTF{reverse_alpha_1} ", "idem-key-1", after_deadline, "A", run_id
        )
    assert exc_conflict.value.reason_code == ReasonCode.KEY_CONFLICT


@pytest.mark.asyncio
async def test_task_locked_and_team_visibility(intake_env) -> None:
    svc: SubmissionService = intake_env["service"]
    progress: FixtureProgressReader = intake_env["progress"]
    run_id: str = intake_env["run_id"]
    now = datetime(2026, 12, 1, 18, 15, 0, tzinfo=timezone.utc)

    # U2 (команда G2) намагається здати T2 до розв'язання T1 -> 409 task_locked
    with pytest.raises(CompetitionError) as exc_locked:
        await svc.accept_submission("T2", "U2", "CTF{reverse_beta_2}", "k-locked", now, "A", run_id)
    assert exc_locked.value.reason_code == ReasonCode.TASK_LOCKED

    # Після зарахування T1 для G2 завдання T2 відкривається
    progress.mark_solved("E1", "G2", "T1")
    receipt = await svc.accept_submission("T2", "U2", "CTF{reverse_beta_2}", "k-unlocked", now, "A", run_id)

    # Напарник по команді U3 (теж G2) має доступ до перегляду квитанції U2
    view_teammate = await svc.get_submission(receipt.id, viewer_id="U3")
    assert view_teammate.id == receipt.id
    assert view_teammate.entry_id == "G2"

    # Гравець іншої команди U1 (G1) отримує 403 forbidden
    with pytest.raises(CompetitionError) as exc_forbidden:
        await svc.get_submission(receipt.id, viewer_id="U1")
    assert exc_forbidden.value.reason_code == ReasonCode.FORBIDDEN


@pytest.mark.asyncio
async def test_ingress_tracker_waits_for_inflight_before_drained(intake_env) -> None:
    tracker: IngressTracker = intake_env["tracker"]
    run_id: str = intake_env["run_id"]

    entered = asyncio.Event()
    release = asyncio.Event()

    async def simulated_inflight_request() -> None:
        async with tracker.track_inflight(run_id):
            entered.set()
            await release.wait()

    req_task = asyncio.create_task(simulated_inflight_request())
    await entered.wait()

    # Запускаємо drain_run, поки запит ще всередині транзакції
    drain_task = asyncio.create_task(tracker.drain_run(run_id))
    await asyncio.sleep(0.05)
    assert not drain_task.done()

    # Нові запити вже відхиляються з 503 service_unavailable
    with pytest.raises(CompetitionError) as exc_draining:
        async with tracker.track_inflight(run_id):
            pass
    assert exc_draining.value.reason_code == ReasonCode.SERVICE_UNAVAILABLE

    # Завершуємо активний запит -> drain_run успішно закінчується
    release.set()
    await req_task
    await drain_task