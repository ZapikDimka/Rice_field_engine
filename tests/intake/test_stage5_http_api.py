from __future__ import annotations

import os
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import text

from competition_engine.config import Settings
from competition_engine.contracts.enums import SubmissionStatus
from competition_engine.intake.api import create_intake_app
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.repository import SubmissionRepository
from competition_engine.intake.worker import VerificationWorker
from tests.doubles import (
    FixtureCatalogAccess,
    FixtureProgressReader,
    FixtureTaskConfigReader,
    InMemoryAuditWriter,
    RecordingFactSink,
    build_default_contract_fixture,
)


@pytest.fixture
async def http_env():
    db_url = os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://competition:competition@127.0.0.1:5433/competition_intake",
    )
    settings = Settings(
        DATABASE_URL=db_url,
        DB_POOL_SIZE=5,
        INGRESS_ID="A",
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
    # Розширюємо вікно події на поточний рік, щоб реальний серверний годинник middleware був усередині вікна
    for event in (fixture["event"], *fixture["events"]):
        event.update(start_at="2020-01-01T00:00:00Z", end_at="2030-01-01T00:00:00Z")

    progress = FixtureProgressReader()
    catalog = FixtureCatalogAccess(fixture=fixture, progress_reader=progress)
    config_reader = FixtureTaskConfigReader(
        fixture=fixture,
        hmac_key=settings.flag_hmac_key,
        key_version=settings.flag_hmac_key_version,
    )
    fact_sink = RecordingFactSink(progress_reader=progress)
    audit = InMemoryAuditWriter()

    app = create_intake_app(
        settings=settings,
        db_manager=db,
        catalog_access=catalog,
        task_config_reader=config_reader,
        audit_writer=audit,
        run_migrations_on_startup=False,
    )

    worker = VerificationWorker(
        db_manager=db,
        task_config_reader=config_reader,
        checked_fact_sink=fact_sink,
        repo=SubmissionRepository(),
        settings=settings,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield {"client": client, "worker": worker}

    await db.dispose()


@pytest.mark.asyncio
async def test_full_http_submission_lifecycle_and_html_history(http_env) -> None:
    client: httpx.AsyncClient = http_env["client"]
    worker: VerificationWorker = http_env["worker"]

    # 1. Health endpoints
    live_res = await client.get("/health/live")
    assert live_res.status_code == 200
    assert live_res.json() == {"status": "ok"}

    ready_res = await client.get("/health/ready")
    assert ready_res.status_code == 200
    assert ready_res.json() == {"status": "ready"}

    # 2. Неавтентифікований запит -> 401 unauthenticated
    unauth = await client.post(
        "/tasks/T1/submissions",
        json={"answer": "CTF{reverse_alpha_1}"},
        headers={"Idempotency-Key": "k-unauth"},
    )
    assert unauth.status_code == 401
    assert unauth.json()["reason_code"] == "unauthenticated"

    # 3. Нове подання -> 202 Accepted + квитанція
    create_res = await client.post(
        "/tasks/T1/submissions",
        json={"answer": "  CTF{reverse_alpha_1}\n"},
        headers={"X-User-Id": "U1", "Idempotency-Key": "http-key-1"},
    )
    assert create_res.status_code == 202
    receipt = create_res.json()
    assert receipt["status"] == "pending"
    assert receipt["received_at"].endswith("Z")
    sub_id = receipt["id"]

    # 4. Повтор із тим самим Idempotency-Key -> 200 OK і та сама квитанція
    retry_res = await client.post(
        "/tasks/T1/submissions",
        json={"answer": "  CTF{reverse_alpha_1}\n"},
        headers={"X-User-Id": "U1", "Idempotency-Key": "http-key-1"},
    )
    assert retry_res.status_code == 200
    assert retry_res.json()["id"] == sub_id

    # 5. Повтор із тим самим ключем, але іншим вмістом -> 409 key_conflict
    conflict_res = await client.post(
        "/tasks/T1/submissions",
        json={"answer": "CTF{other_flag}"},
        headers={"X-User-Id": "U1", "Idempotency-Key": "http-key-1"},
    )
    assert conflict_res.status_code == 409
    assert conflict_res.json()["reason_code"] == "key_conflict"

    # 6. Монітор організатора до обробки черги
    mon_before = await client.get("/events/E1/monitor", headers={"X-User-Id": "ORG1"})
    assert mon_before.status_code == 200
    assert mon_before.json()["pending_count"] == 1
    monitor_page = await client.get("/events/E1/monitor/view", headers={"X-User-Id": "ORG1"})
    assert monitor_page.status_code == 200 and monitor_page.headers["cache-control"] == "no-store"
    assert 'id="pending-count">1</strong>' in monitor_page.text
    assert 'id="processing-error-count">0</strong>' in monitor_page.text
    oldest = mon_before.json()["oldest_pending_at"].replace("Z", "+00:00")
    assert f'id="oldest-pending"><time datetime="{oldest}"' in monitor_page.text
    assert 'id="latest-snapshot">' in monitor_page.text and 'href="/ui/organizer' not in monitor_page.text
    assert sub_id not in monitor_page.text

    # 7. Фоновий воркер перевіряє чергу
    assert await worker.run_batch(batch_size=10) == 1

    # 8. Перевірка статусу після F5 -> correct
    status_res = await client.get(f"/submissions/{sub_id}", headers={"X-User-Id": "U1"})
    assert status_res.status_code == 200
    assert status_res.json()["status"] == SubmissionStatus.CORRECT.value

    # 9. HTML-сторінка історії подань
    html_res = await client.get("/events/E1/submissions/history", headers={"X-User-Id": "U1"})
    assert html_res.status_code == 200
    assert sub_id in html_res.text
    assert "correct" in html_res.text
    assert f'id="receipt-{sub_id}"' in html_res.text and f'href="#receipt-{sub_id}"' in html_res.text
    assert 'Правильно' in html_res.text and 'CTF{reverse_alpha_1}' not in html_res.text
    other = await client.get("/events/E1/submissions/history", headers={"X-User-Id": "U3"})
    assert other.status_code == 200 and 'Квитанцій ще немає' in other.text
    assert sub_id not in other.text and 'id="receipt-' not in other.text

    # 10. Prometheus метрики
    metrics_res = await client.get("/metrics")
    assert metrics_res.status_code == 200
    assert "competition_submissions_received_total" in metrics_res.text


@pytest.mark.asyncio
async def test_numeric_intake_uses_the_same_queue_and_worker(http_env) -> None:
    client, worker = http_env["client"], http_env["worker"]
    user = {"X-User-Id": "U1"}
    invalid = await client.post("/tasks/TN/submissions", json={"answer": "1e9999999"},
                                headers=user | {"Idempotency-Key": "bad"})
    assert invalid.status_code == 422 and invalid.json()["reason_code"] == "invalid_input"
    assert await worker.run_batch() == 0
    receipts = []
    for key, value in (("right", "-2.51"), ("wrong", "-2.48")):
        response = await client.post("/tasks/TN/submissions", json={"answer": value},
                                     headers=user | {"Idempotency-Key": key})
        assert response.status_code == 202 and response.json()["status"] == "pending"
        receipts.append(response.json()["status_url"])
    assert await worker.run_batch() == 2
    for url, status in zip(receipts, ("correct", "incorrect"), strict=True):
        response = await client.get(url, headers=user)
        assert response.status_code == 200 and response.json()["status"] == status
        assert "expected_value" not in response.text and "absolute_tolerance" not in response.text
    history = await client.get("/events/EN/submissions/me", headers=user)
    assert history.status_code == 200
    assert {item["id"] for item in history.json()["items"]} == {url.rsplit("/", 1)[1] for url in receipts}
    # Членство у CTF-події E1 не дає доступу до історії числової EN, навіть з посиланням на T1.
    outsider = await client.get("/events/EN/submissions/me?task_id=T1", headers={"X-User-Id": "U3"})
    assert outsider.status_code == 403