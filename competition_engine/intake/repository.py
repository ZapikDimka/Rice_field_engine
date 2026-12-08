from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from competition_engine.contracts.enums import IngressStatus, SubmissionStatus
from competition_engine.contracts.models import ensure_utc
from competition_engine.contracts.async_transaction import Transaction
from competition_engine.intake.models import IngressRunModel, SubmissionModel


@dataclass(frozen=True)
class EventQueueStats:
    pending_count: int
    processing_error_count: int
    oldest_pending_at: datetime | None


class SubmissionRepository:
    """
    Довговічна черга PostgreSQL та облік ключів ідемпотентності (об'єкт submission_repo).
    """

    def _session(self, tx: Transaction) -> AsyncSession:
        return tx.session

    async def find_by_key(
        self,
        event_id: str,
        author_id: str,
        idempotency_key: str,
        tx: Transaction,
    ) -> SubmissionModel | None:
        session = self._session(tx)
        stmt = select(SubmissionModel).where(
            SubmissionModel.event_id == event_id,
            SubmissionModel.author_id == author_id,
            SubmissionModel.idempotency_key == idempotency_key,
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def insert_submission(
        self,
        submission: SubmissionModel,
        tx: Transaction,
    ) -> tuple[SubmissionModel, bool]:
        """
        Вставляє нову спробу у БД.
        Повертає (запис, created: bool).
        Якщо інший вузол паралельно встиг вставити запис із тим самим
        (event_id, author_id, idempotency_key), перечитує переможний запис
        і повертає (winning_submission, False).
        """
        session = self._session(tx)
        try:
            async with session.begin_nested():
                session.add(submission)
                await session.flush()
            return submission, True
        except IntegrityError as exc:
            orig = getattr(exc, "orig", None)
            constraint_name = getattr(orig, "constraint_name", "") or ""
            err_msg = str(exc)
            if (
                "uq_submissions_event_author_key" in constraint_name
                or "uq_submissions_event_author_key" in err_msg
                or "duplicate key value" in err_msg.lower()
            ):
                existing = await self.find_by_key(
                    event_id=submission.event_id,
                    author_id=submission.author_id,
                    idempotency_key=submission.idempotency_key,
                    tx=tx,
                )
                if existing is not None:
                    return existing, False
            raise

    async def claim_pending(
        self,
        batch_size: int,
        tx: Transaction,
        now: datetime | None = None,
    ) -> list[SubmissionModel]:
        """
        Забирає партію спроб у статусі pending із блокуванням SKIP LOCKED.
        """
        session = self._session(tx)
        current_time = ensure_utc(now) if now is not None else datetime.now(timezone.utc)

        stmt = (
            select(SubmissionModel)
            .where(
                SubmissionModel.status == SubmissionStatus.PENDING.value,
                (SubmissionModel.retry_at.is_(None)) | (SubmissionModel.retry_at <= current_time),
            )
            .order_by(
                SubmissionModel.retry_at.asc().nulls_first(),
                SubmissionModel.received_at.asc(),
                SubmissionModel.submission_id.asc(),
            )
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def get_by_id(
        self,
        submission_id: str,
        tx: Transaction,
    ) -> SubmissionModel | None:
        session = self._session(tx)
        stmt = select(SubmissionModel).where(SubmissionModel.submission_id == submission_id)
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def list_by_entry(
        self,
        event_id: str,
        entry_id: str,
        tx: Transaction,
    ) -> list[SubmissionModel]:
        session = self._session(tx)
        stmt = (
            select(SubmissionModel)
            .where(
                SubmissionModel.event_id == event_id,
                SubmissionModel.entry_id == entry_id,
            )
            .order_by(
                SubmissionModel.received_at.desc(),
                SubmissionModel.submission_id.desc(),
            )
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def mark_checked(
        self,
        submission_id: str,
        status: SubmissionStatus,
        correct: bool,
        checked_at: datetime,
        tx: Transaction,
    ) -> None:
        session = self._session(tx)
        stmt = (
            update(SubmissionModel)
            .where(SubmissionModel.submission_id == submission_id)
            .values(
                status=status.value,
                correct=correct,
                checked_at=ensure_utc(checked_at),
                retry_at=None,
                error_code=None,
            )
        )
        await session.execute(stmt)

    async def schedule_retry(
        self,
        submission_id: str,
        retry_count: int,
        retry_at: datetime,
        error_code: str,
        tx: Transaction,
    ) -> None:
        session = self._session(tx)
        stmt = (
            update(SubmissionModel)
            .where(SubmissionModel.submission_id == submission_id)
            .values(
                status=SubmissionStatus.PENDING.value,
                retry_count=retry_count,
                retry_at=ensure_utc(retry_at),
                error_code=error_code,
            )
        )
        await session.execute(stmt)

    async def mark_processing_error(
        self,
        submission_id: str,
        retry_count: int,
        error_code: str,
        tx: Transaction,
    ) -> None:
        session = self._session(tx)
        stmt = (
            update(SubmissionModel)
            .where(SubmissionModel.submission_id == submission_id)
            .values(
                status=SubmissionStatus.PROCESSING_ERROR.value,
                retry_count=retry_count,
                retry_at=None,
                error_code=error_code,
            )
        )
        await session.execute(stmt)

    async def requeue_submission(
        self,
        submission_id: str,
        tx: Transaction,
    ) -> SubmissionModel | None:
        session = self._session(tx)
        stmt = (
            update(SubmissionModel)
            .where(SubmissionModel.submission_id == submission_id)
            .values(
                status=SubmissionStatus.PENDING.value,
                retry_count=0,
                retry_at=None,
                error_code=None,
            )
            .returning(SubmissionModel)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_event_queue_stats(
        self,
        event_id: str,
        tx: Transaction,
    ) -> EventQueueStats:
        session = self._session(tx)

        pending_stmt = select(
            func.count(SubmissionModel.submission_id),
            func.min(SubmissionModel.received_at),
        ).where(
            SubmissionModel.event_id == event_id,
            SubmissionModel.status == SubmissionStatus.PENDING.value,
        )
        pending_res = await session.execute(pending_stmt)
        pending_count, oldest_pending_at = pending_res.one()

        error_stmt = select(func.count(SubmissionModel.submission_id)).where(
            SubmissionModel.event_id == event_id,
            SubmissionModel.status == SubmissionStatus.PROCESSING_ERROR.value,
        )
        error_res = await session.execute(error_stmt)
        processing_error_count = error_res.scalar_one()

        return EventQueueStats(
            pending_count=int(pending_count or 0),
            processing_error_count=int(processing_error_count or 0),
            oldest_pending_at=ensure_utc(oldest_pending_at) if oldest_pending_at else None,
        )

    # --- Методи для IngressRun ---

    async def insert_ingress_run(
        self,
        run: IngressRunModel,
        tx: Transaction,
    ) -> IngressRunModel:
        session = self._session(tx)
        session.add(run)
        await session.flush()
        return run

    async def update_ingress_run_status(
        self,
        ingress_run_id: str,
        status: IngressStatus,
        drained_at: datetime | None,
        tx: Transaction,
    ) -> None:
        session = self._session(tx)
        stmt = (
            update(IngressRunModel)
            .where(IngressRunModel.ingress_run_id == ingress_run_id)
            .values(
                status=status.value,
                drained_at=ensure_utc(drained_at) if drained_at is not None else None,
            )
        )
        await session.execute(stmt)