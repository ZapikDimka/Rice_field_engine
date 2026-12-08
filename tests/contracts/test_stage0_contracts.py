from __future__ import annotations

from datetime import datetime, timezone

import pytest

from competition_engine.contracts import (
    AccessStatus,
    CheckedSubmission,
    CompetitionError,
    ReasonCode,
    ScoringConfig,
    SubmissionReceipt,
    SubmissionStatus,
)
from tests.doubles import (
    FixtureCatalogAccess,
    FixtureProgressReader,
    FixtureTaskConfigReader,
    RecordingFactSink,
    build_default_contract_fixture,
)


class DummyTx:
    @property
    def session(self) -> None:
        return None

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


def test_receipt_serializes_utc_with_z() -> None:
    receipt = SubmissionReceipt(
        id="s17",
        received_at=datetime(2026, 12, 1, 18, 9, 10, 125000, tzinfo=timezone.utc),
        status=SubmissionStatus.PENDING,
        status_url="/submissions/s17",
    )
    dumped = receipt.model_dump(mode="json")
    assert dumped == {
        "id": "s17",
        "received_at": "2026-12-01T18:09:10.125000Z",
        "status": "pending",
        "status_url": "/submissions/s17",
    }


def test_scoring_config_invariants() -> None:
    cfg = ScoringConfig(first_points=120, base_points=100, decay=1, floor=1)
    assert cfg.first_points == 120

    with pytest.raises(ValueError, match="floor must be <= base_points"):
        ScoringConfig(first_points=120, base_points=50, decay=1, floor=60)

    with pytest.raises(ValueError, match="first_points must be >= base_points"):
        ScoringConfig(first_points=90, base_points=100, decay=1, floor=1)


@pytest.mark.asyncio
async def test_fixture_catalog_access_and_unlock_rules() -> None:
    fixture = build_default_contract_fixture()
    progress = FixtureProgressReader()
    catalog = FixtureCatalogAccess(fixture=fixture, progress_reader=progress)

    t_start = datetime(2026, 12, 1, 18, 5, 0, tzinfo=timezone.utc)

    # T1 відкрите зі старту
    ctx_t1 = await catalog.resolve_access("T1", "U1", t_start)
    assert ctx_t1.entry_id == "G1"
    assert ctx_t1.access_status == AccessStatus.OPEN

    # T2 закрите до розв'язання T1
    ctx_t2_locked = await catalog.resolve_access("T2", "U1", t_start)
    assert ctx_t2_locked.access_status == AccessStatus.LOCKED

    # Після розв'язання T1 командою G1 завдання T2 відкривається
    progress.mark_solved("E1", "G1", "T1")
    ctx_t2_open = await catalog.resolve_access("T2", "U1", t_start)
    assert ctx_t2_open.access_status == AccessStatus.OPEN

    # T3 відкривається за розкладом о 19:00 UTC
    ctx_t3_early = await catalog.resolve_access("T3", "U1", t_start)
    assert ctx_t3_early.access_status == AccessStatus.LOCKED

    ctx_t3_open = await catalog.resolve_access(
        "T3",
        "U1",
        datetime(2026, 12, 1, 19, 0, 0, tzinfo=timezone.utc),
    )
    assert ctx_t3_open.access_status == AccessStatus.OPEN

    # Незареєстрований користувач отримує FORBIDDEN
    with pytest.raises(CompetitionError) as exc_info:
        await catalog.resolve_access("T1", "UNKNOWN_USER", t_start)
    assert exc_info.value.reason_code == ReasonCode.FORBIDDEN


@pytest.mark.asyncio
async def test_recording_fact_sink_out_of_order_first_blood() -> None:
    progress = FixtureProgressReader()
    sink = RecordingFactSink(progress_reader=progress)
    tx = DummyTx()

    # S2 від G2 прийшла пізніше (18:01:00), але першою потрапила в обробку
    res_s2 = await sink.apply_checked(
        CheckedSubmission(
            event_id="E1",
            task_id="T1",
            entry_id="G2",
            submission_id="S2",
            ingress_id="B",
            received_at=datetime(2026, 12, 1, 18, 1, 0, tzinfo=timezone.utc),
            correct=True,
        ),
        tx,
    )
    assert res_s2.new_solve is True
    assert res_s2.winner_changed is True
    assert res_s2.unique_solves == 1

    # S1 від G1 прийнята раніше (18:00:30), але оброблена другою -> перехоплює first blood
    res_s1 = await sink.apply_checked(
        CheckedSubmission(
            event_id="E1",
            task_id="T1",
            entry_id="G1",
            submission_id="S1",
            ingress_id="A",
            received_at=datetime(2026, 12, 1, 18, 0, 30, tzinfo=timezone.utc),
            correct=True,
        ),
        tx,
    )
    assert res_s1.new_solve is True
    assert res_s1.winner_changed is True
    assert res_s1.unique_solves == 2

    # S3 від іншого члена команди G2 -> не створює новий розв'язок
    res_s3 = await sink.apply_checked(
        CheckedSubmission(
            event_id="E1",
            task_id="T1",
            entry_id="G2",
            submission_id="S3",
            ingress_id="A",
            received_at=datetime(2026, 12, 1, 18, 2, 0, tzinfo=timezone.utc),
            correct=True,
        ),
        tx,
    )
    assert res_s3.new_solve is False
    assert res_s3.winner_changed is False
    assert res_s3.unique_solves == 2