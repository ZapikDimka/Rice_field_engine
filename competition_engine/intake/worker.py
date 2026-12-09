from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Callable

from pydantic import TypeAdapter

from competition_engine.config import Settings, get_settings
from competition_engine.contracts.enums import SubmissionStatus
from competition_engine.contracts.models import (
    CheckedSubmission,
    PreparedAnswer,
    ensure_utc,
)
from competition_engine.contracts.async_ports import CheckedFactSink, TaskConfigReader
from competition_engine.contracts.async_transaction import Transaction
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.models import SubmissionModel
from competition_engine.intake.repository import SubmissionRepository
from competition_engine.catalog.modules import ModuleRegistry, build_module_registry

logger = logging.getLogger(__name__)

_PREPARED_ANSWER_ADAPTER: TypeAdapter[PreparedAnswer] = TypeAdapter(PreparedAnswer)


class VerificationWorker:
    """
    Фоновий обробник перевірки відповідей (об'єкт verification_worker).
    Виконує перевірку, обмежені повтори та транзакційну передачу факту в залік.
    """

    def __init__(
        self,
        db_manager: DatabaseManager,
        task_config_reader: TaskConfigReader,
        checked_fact_sink: CheckedFactSink,
        repo: SubmissionRepository | None = None,
        module_registry: ModuleRegistry | None = None,
        settings: Settings | None = None,
        base_retry_delay_seconds: float = 1.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db_manager
        self._config_reader = task_config_reader
        self._fact_sink = checked_fact_sink
        self._repo = repo or SubmissionRepository()
        self._settings = settings or get_settings()
        self._modules = module_registry or build_module_registry(self._settings)
        self._base_retry_delay_seconds = base_retry_delay_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _compute_backoff(self, retry_count: int) -> timedelta:
        delay = self._base_retry_delay_seconds * (2 ** max(0, retry_count - 1))
        return timedelta(seconds=delay)

    async def process_submission(
        self,
        submission: SubmissionModel,
        tx: Transaction,
    ) -> None:
        """
        Обробляє одну спробу в межах переданої транзакції tx.
        Не викликає commit() самостійно.
        """
        task_config = await self._config_reader.get_config(
            task_id=submission.task_id,
            config_version=submission.config_version,
        )
        prepared = _PREPARED_ANSWER_ADAPTER.validate_python(submission.prepared_answer)
        if submission.checker_version != task_config.checker_version:
            raise ValueError('Версія перевірки подання не відповідає конфігурації завдання.')
        module = self._modules.for_intake_config(task_config)
        is_correct = module.check(answer=prepared, task_config=task_config)

        received_at = ensure_utc(submission.received_at)
        fact = CheckedSubmission(
            event_id=submission.event_id,
            task_id=submission.task_id,
            entry_id=submission.entry_id,
            submission_id=submission.submission_id,
            ingress_id=submission.ingress_id,
            received_at=received_at,
            correct=is_correct,
        )

        apply_result = await self._fact_sink.apply_checked(fact=fact, tx=tx)

        if not is_correct:
            final_status = SubmissionStatus.INCORRECT
        elif apply_result.new_solve:
            final_status = SubmissionStatus.CORRECT
        else:
            final_status = SubmissionStatus.ALREADY_SOLVED

        checked_at = ensure_utc(self._clock())
        await self._repo.mark_checked(
            submission_id=submission.submission_id,
            status=final_status,
            correct=is_correct,
            checked_at=checked_at,
            tx=tx,
        )

    async def _record_failure_diagnostic(
        self,
        submission_id: str,
        current_retry_count: int,
        error_code: str,
    ) -> None:
        """
        Окремою короткою транзакцією після відкату невдалої обробки
        фіксує лічильник повторів або переводить спробу в processing_error.
        """
        next_retry = current_retry_count + 1
        now = ensure_utc(self._clock())

        async with self._db.transaction() as diag_tx:
            if next_retry >= self._settings.worker_max_retries:
                await self._repo.mark_processing_error(
                    submission_id=submission_id,
                    retry_count=next_retry,
                    error_code=error_code,
                    tx=diag_tx,
                )
            else:
                retry_at = now + self._compute_backoff(next_retry)
                await self._repo.schedule_retry(
                    submission_id=submission_id,
                    retry_count=next_retry,
                    retry_at=retry_at,
                    error_code=error_code,
                    tx=diag_tx,
                )

    async def run_batch(self, batch_size: int | None = None) -> int:
        """
        Забирає та обробляє одну партію pending-спроб.
        Повертає кількість спроб, взятих із черги в цій партії.
        """
        limit = batch_size if batch_size is not None else self._settings.worker_batch_size
        failed_items: list[tuple[str, int, str]] = []

        async with self._db.transaction() as tx:
            claimed = await self._repo.claim_pending(
                batch_size=limit,
                tx=tx,
                now=self._clock(),
            )
            if not claimed:
                return 0

            for sub in claimed:
                try:
                    async with tx.session.begin_nested():
                        await self.process_submission(submission=sub, tx=tx)
                except Exception as exc:
                    error_code = type(exc).__name__
                    logger.warning(
                        "Verification failed for submission_id=%s (attempt %s/%s): %s",
                        sub.submission_id,
                        sub.retry_count + 1,
                        self._settings.worker_max_retries,
                        exc,
                    )
                    failed_items.append((sub.submission_id, sub.retry_count, error_code))

        # Діагностику невдалих спроб фіксуємо окремими транзакціями після відкату їхніх savepoint
        for sub_id, prev_retries, err_code in failed_items:
            await self._record_failure_diagnostic(
                submission_id=sub_id,
                current_retry_count=prev_retries,
                error_code=err_code,
            )

        return len(claimed)

    async def run_forever(
        self,
        stop_event: asyncio.Event,
        poll_interval_seconds: float = 0.05,
        batch_size: int | None = None,
    ) -> None:
        """Фоновий цикл воркера для окремого контейнера."""
        while not stop_event.is_set():
            processed = await self.run_batch(batch_size=batch_size)
            if processed == 0:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=poll_interval_seconds)
                except asyncio.TimeoutError:
                    continue