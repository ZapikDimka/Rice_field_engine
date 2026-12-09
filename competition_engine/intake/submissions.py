from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import text

from competition_engine.config import Settings, get_settings
from competition_engine.contracts.enums import (
    AccessStatus,
    AuditAction,
    ReasonCode,
    SubmissionStatus,
)
from competition_engine.contracts.errors import CompetitionError
from competition_engine.contracts.models import (
    EventMonitor,
    MySubmissions,
    SubmissionReceipt,
    SubmissionView,
    ensure_utc,
)
from competition_engine.contracts.async_ports import (
    AuditWriterPort,
    CatalogAccessPort,
    TaskConfigReader,
)
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.ingress import IngressTracker
from competition_engine.intake.models import SubmissionModel
from competition_engine.intake.repository import SubmissionRepository
from competition_engine.catalog.modules import ModuleRegistry, build_module_registry


def compute_request_fingerprint(task_id: str, raw_answer: str, request_hmac_key: str) -> bytes:
    """
    Однозначна канонічна серіалізація (task_id, початковий answer) + HMAC-SHA256
    на окремому ключі REQUEST_HMAC_KEY (не залежить від нормалізації CTF-прапора).
    """
    canonical = json.dumps(
        {"task_id": task_id, "answer": raw_answer},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hmac.new(request_hmac_key.encode("utf-8"), canonical, hashlib.sha256).digest()


class SubmissionService:
    """
    Сервіс приймання відповідей, ідемпотентних квитанцій та перегляду історії
    (об'єкт submission_service).
    """

    def __init__(
        self,
        db_manager: DatabaseManager,
        catalog_access: CatalogAccessPort,
        task_config_reader: TaskConfigReader,
        repo: SubmissionRepository | None = None,
        module_registry: ModuleRegistry | None = None,
        ingress_tracker: IngressTracker | None = None,
        audit_writer: AuditWriterPort | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._db = db_manager
        self._catalog = catalog_access
        self._config_reader = task_config_reader
        self._repo = repo or SubmissionRepository()
        self._tracker = ingress_tracker
        self._audit = audit_writer
        self._settings = settings or get_settings()
        self._modules = module_registry or build_module_registry(self._settings)

    def _to_receipt(self, model: SubmissionModel) -> SubmissionReceipt:
        return SubmissionReceipt(
            id=model.submission_id,
            received_at=ensure_utc(model.received_at),
            status=SubmissionStatus(model.status),
            status_url=f"/submissions/{model.submission_id}",
        )

    def _to_view(self, model: SubmissionModel) -> SubmissionView:
        return SubmissionView(
            id=model.submission_id,
            task_id=model.task_id,
            entry_id=model.entry_id,
            author_id=model.author_id,
            received_at=ensure_utc(model.received_at),
            status=SubmissionStatus(model.status),
        )

    async def accept_submission_with_outcome(
        self,
        task_id: str,
        author_id: str,
        answer: str,
        idempotency_key: str,
        received_at: datetime,
        ingress_id: str,
        ingress_run_id: str | None = None,
    ) -> tuple[SubmissionReceipt, bool]:
        """
        Реєструє відповідь або повертає наявну квитанцію при повторі.
        Повертає (SubmissionReceipt, created: bool), де:
          - created=True  -> нове подання (HTTP 202)
          - created=False -> ідемпотентний повтор (HTTP 200)
        """
        if not idempotency_key or not idempotency_key.strip():
            raise CompetitionError(
                ReasonCode.INVALID_INPUT,
                "Idempotency-Key header is required and cannot be empty",
            )
        if not isinstance(answer, str):
            raise CompetitionError(ReasonCode.INVALID_INPUT, "Answer must be a string")

        answer_bytes = answer.encode("utf-8")
        if len(answer_bytes) > self._settings.submission_max_bytes:
            raise CompetitionError(
                ReasonCode.QUOTA_EXCEEDED,
                f"Answer exceeds maximum size of {self._settings.submission_max_bytes} bytes",
            )

        ts = ensure_utc(received_at)
        fingerprint = compute_request_fingerprint(
            task_id=task_id,
            raw_answer=answer,
            request_hmac_key=self._settings.request_hmac_key,
        )

        # Отримуємо контекст події, членства та прав на момент приймання
        access_ctx = await self._catalog.resolve_access(
            task_id=task_id,
            author_id=author_id,
            received_at=ts,
        )

        # Крок 1. Перевірка ідемпотентного повтору ДО перевірки дедлайну і блокування рівня
        async with self._db.transaction() as tx:
            existing = await self._repo.find_by_key(
                event_id=access_ctx.event_id,
                author_id=author_id,
                idempotency_key=idempotency_key,
                tx=tx,
            )

        if existing is not None:
            if hmac.compare_digest(bytes(existing.fingerprint), fingerprint):
                return self._to_receipt(existing), False
            raise CompetitionError(
                ReasonCode.KEY_CONFLICT,
                "Idempotency-Key was already used with a different task or answer",
            )

        # Крок 2. Для нової спроби перевіряємо вікно [start_at, end_at) та відкритість завдання
        if ts < access_ctx.start_at:
            raise CompetitionError(
                ReasonCode.EVENT_NOT_OPEN,
                "Competition has not started yet",
            )
        if ts >= access_ctx.end_at:
            raise CompetitionError(
                ReasonCode.EVENT_CLOSED,
                "Competition deadline has passed",
            )
        if access_ctx.access_status != AccessStatus.OPEN:
            raise CompetitionError(
                ReasonCode.TASK_LOCKED,
                "Task is locked for this participant",
            )

        # Крок 3. Приватна конфігурація визначає версію модуля та формат відповіді для черги.
        task_config = await self._config_reader.get_config(
            task_id=task_id,
            config_version=access_ctx.config_version,
        )
        if (task_config.module_key != access_ctx.module_key or task_config.checker_type != access_ctx.checker_type
                or task_config.checker_version != access_ctx.checker_version):
            raise CompetitionError(ReasonCode.INVALID_INPUT, 'Конфігурація перевірки не відповідає завданню.')
        module = self._modules.for_intake_config(task_config)
        try:
            prepared = module.prepare_answer(answer=answer, task_config=task_config)
        except ValueError as exc:
            raise CompetitionError(ReasonCode.INVALID_INPUT, str(exc)) from exc

        # Повтори та запити поза вікном не потребують запуску нового процесу після рестарту.
        if ingress_run_id is None:
            if self._tracker is None:
                raise RuntimeError("Для нового подання потрібен запуск вузла приймання")
            ingress_run_id = await self._tracker.ensure_run_for_event(access_ctx.event_id, ingress_id)

        submission_id = str(uuid.uuid4())
        new_record = SubmissionModel(
            submission_id=submission_id,
            event_id=access_ctx.event_id,
            task_id=task_id,
            entry_id=access_ctx.entry_id,
            author_id=author_id,
            idempotency_key=idempotency_key,
            fingerprint=fingerprint,
            received_at=ts,
            ingress_id=ingress_id,
            ingress_run_id=ingress_run_id,
            checker_version=access_ctx.checker_version,
            config_version=access_ctx.config_version,
            prepared_answer=prepared.model_dump(mode="json"),
            status=SubmissionStatus.PENDING.value,
            correct=None,
            checked_at=None,
            retry_count=0,
            retry_at=None,
            error_code=None,
        )

        # Крок 4. Запис у PostgreSQL під захистом трекера активних приймань та UNIQUE-обмеження
        async def _persist() -> tuple[SubmissionModel, bool]:
            async with self._db.transaction() as tx:
                return await self._repo.insert_submission(new_record, tx)

        if self._tracker is not None:
            async with self._tracker.track_inflight(ingress_run_id):
                stored, created = await _persist()
        else:
            stored, created = await _persist()

        if not created:
            if hmac.compare_digest(bytes(stored.fingerprint), fingerprint):
                return self._to_receipt(stored), False
            raise CompetitionError(
                ReasonCode.KEY_CONFLICT,
                "Idempotency-Key was already used with a different task or answer",
            )

        return self._to_receipt(stored), True

    async def accept_submission(
        self,
        task_id: str,
        author_id: str,
        answer: str,
        idempotency_key: str,
        received_at: datetime,
        ingress_id: str,
        ingress_run_id: str,
    ) -> SubmissionReceipt:
        """Контрактний метод розділу 6 специфікації."""
        receipt, _ = await self.accept_submission_with_outcome(
            task_id=task_id,
            author_id=author_id,
            answer=answer,
            idempotency_key=idempotency_key,
            received_at=received_at,
            ingress_id=ingress_id,
            ingress_run_id=ingress_run_id,
        )
        return receipt

    async def get_submission(
        self,
        submission_id: str,
        viewer_id: str,
    ) -> SubmissionView:
        """
        Повертає стан спроби власнику або члену тієї самої команди (entry_id).
        """
        async with self._db.transaction() as tx:
            record = await self._repo.get_by_id(submission_id=submission_id, tx=tx)

        if record is None:
            raise CompetitionError(
                ReasonCode.NOT_FOUND,
                f"Submission '{submission_id}' not found",
            )

        if record.author_id != viewer_id:
            # Перевіряємо, чи входить viewer_id у той самий заліковий запис (команду)
            ctx = await self._catalog.resolve_access(
                task_id=record.task_id,
                author_id=viewer_id,
                received_at=datetime.now(timezone.utc),
            )
            if ctx.entry_id != record.entry_id:
                raise CompetitionError(
                    ReasonCode.FORBIDDEN,
                    "You do not have permission to view this submission",
                )

        return self._to_view(record)

    async def list_my_submissions(
        self,
        event_id: str,
        viewer_id: str,
    ) -> MySubmissions:
        """
        Повертає історію спроб учасника або його команди в межах події.
        """
        entry_id = await self._catalog.resolve_event_entry(event_id=event_id, author_id=viewer_id)
        async with self._db.transaction() as tx:
            records = await self._repo.list_by_entry(
                event_id=event_id,
                entry_id=entry_id,
                tx=tx,
            )

        return MySubmissions(items=[self._to_view(r) for r in records])

    async def requeue_submission(
        self,
        submission_id: str,
        owner_id: str,
        request_id: str,
    ) -> SubmissionView:
        """
        Службове повернення спроби зі статусу processing_error назад у чергу pending.
        """
        async with self._db.transaction() as tx:
            record = await self._repo.get_by_id(submission_id=submission_id, tx=tx)
            if record is None:
                raise CompetitionError(
                    ReasonCode.NOT_FOUND,
                    f"Submission '{submission_id}' not found",
                )
            await self._require_event_owner(record.event_id, owner_id, tx)
            if record.status != SubmissionStatus.PROCESSING_ERROR.value:
                raise CompetitionError(
                    ReasonCode.INVALID_TRANSITION,
                    f"Cannot requeue submission in status '{record.status}'",
                )

            updated = await self._repo.requeue_submission(submission_id=submission_id, tx=tx)
            assert updated is not None

            if self._audit is not None:
                await self._audit.record(
                    action=AuditAction.ATTEMPT_REQUEUED,
                    object_id=submission_id,
                    actor_id=owner_id,
                    event_id=record.event_id,
                    request_id=request_id,
                    tx=tx,
                )

        return self._to_view(updated)

    async def _require_event_owner(self, event_id, owner_id, tx):
        if self._settings.deployment_profile != 'integrated':
            return  # Автономний intake не має таблиці events; роль перевіряє його HTTP-порт.
        row = (await tx.session.execute(text(
            'SELECT owner_id, published_at FROM events WHERE event_id=:eid'
        ), {'eid':event_id})).first()
        if row is None or (row.published_at is None and row.owner_id != owner_id):
            raise CompetitionError(ReasonCode.NOT_FOUND, 'Подію не знайдено.')
        if row.owner_id != owner_id:
            raise CompetitionError(ReasonCode.FORBIDDEN, 'Дія доступна лише власнику події.')

    async def get_event_monitor(
        self,
        event_id: str,
        *, owner_id: str | None = None,
    ) -> EventMonitor:
        """Зведення черги події для панелі організатора."""
        async with self._db.transaction() as tx:
            await self._require_event_owner(event_id, owner_id, tx)
            latest_snapshot_at = None
            if self._settings.deployment_profile == 'integrated':
                latest_snapshot_at = (await tx.session.execute(text(
                    "SELECT built_at FROM leaderboard_snapshots WHERE event_id=:eid AND status='ready' "
                    "ORDER BY version DESC LIMIT 1"
                ), {'eid':event_id})).scalar_one_or_none()
            stats = await self._repo.get_event_queue_stats(event_id=event_id, tx=tx)

        return EventMonitor(
            event_id=event_id,
            pending_count=stats.pending_count,
            processing_error_count=stats.processing_error_count,
            oldest_pending_at=stats.oldest_pending_at,
            latest_snapshot_at=latest_snapshot_at,
        )