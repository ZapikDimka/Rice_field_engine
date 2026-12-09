from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from competition_engine.contracts.enums import AuditAction
from competition_engine.contracts.models import (
    ApplyResult,
    CheckedSubmission,
    SolvedTaskSet,
    StoredTaskConfig,
    TaskAccessContext,
)
from competition_engine.contracts.async_transaction import Transaction


@runtime_checkable
class CatalogAccessPort(Protocol):
    """Контракт частин 1 і 2: визначення доступу на момент приймання."""

    async def resolve_access(
        self,
        task_id: str,
        author_id: str,
        received_at: datetime,
    ) -> TaskAccessContext:
        ...

    async def resolve_event_entry(self, event_id: str, author_id: str) -> str:
        """Заліковий запис у події для читання власної історії без прив’язки до завдання."""
        ...


@runtime_checkable
class TaskConfigReader(Protocol):
    """Внутрішній доступ до закріпленої приватної конфігурації завдання."""

    async def get_config(
        self,
        task_id: str,
        config_version: int,
    ) -> StoredTaskConfig:
        ...


@runtime_checkable
class CheckedFactSink(Protocol):
    """Контракт частин 2 і 3: атомарний запис факту перевірки у транзакції worker."""

    async def apply_checked(
        self,
        fact: CheckedSubmission,
        tx: Transaction,
    ) -> ApplyResult:
        ...


@runtime_checkable
class ProgressPort(Protocol):
    """Контракт частин 3 і 1: читання підтвердженого прогресу розв'язань."""

    async def get_solved_tasks(
        self,
        event_id: str,
        entry_id: str,
    ) -> SolvedTaskSet:
        ...


@runtime_checkable
class AuditWriterPort(Protocol):
    """Контракт запису в журнал подій у межах транзакції власника операції."""

    async def record(
        self,
        action: AuditAction,
        object_id: str | None,
        actor_id: str | None,
        event_id: str | None,
        request_id: str,
        tx: Transaction,
    ) -> None:
        ...
