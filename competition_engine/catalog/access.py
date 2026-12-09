"""CatalogAccessService (CatalogAccessPort для приймання) і TaskConfigReader (еталон для перевірника)."""
from dataclasses import dataclass
from datetime import datetime

from pydantic import TypeAdapter

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.ports import ProgressPort
from competition_engine.contracts.transaction import Transaction
from competition_engine.contracts.types import (
    AccessStatus, ReasonCode, StoredTaskConfig, TaskAccessContext,
)
from . import store
from .db import connect
from .rules import task_access

_STORED_CONFIG = TypeAdapter(StoredTaskConfig)


@dataclass(frozen=True)
class Viewer:
    """Хто дивиться на подію: власник (бачить усе) або учасник заліку."""
    user_id: str
    entry_id: str | None
    is_owner: bool


def resolve_viewer(tx: Transaction, event: store.EventRow, user_id: str) -> Viewer:
    if event.owner_id == user_id:
        return Viewer(user_id, None, True)
    entry_id = store.entry_of(tx, event.event_id, user_id)
    if entry_id is None:
        raise DomainError(ReasonCode.FORBIDDEN, 'Каталог доступний учасникам, зареєстрованим у події.')
    return Viewer(user_id, entry_id, False)


def solved_for(progress_reader: ProgressPort, event_id: str, viewer: Viewer) -> frozenset[str]:
    if viewer.entry_id is None:
        return frozenset()
    return frozenset(progress_reader.get_solved_tasks(event_id, viewer.entry_id).solved_tasks)


def access_for(viewer: Viewer, task: store.TaskRow, event: store.EventRow, solved: frozenset[str],
               at: datetime) -> AccessStatus:
    return AccessStatus.OPEN if viewer.is_owner else task_access(task.unlock, event.window, solved, at)


def _published_membership(tx: Transaction, event_id: str, author_id: str) -> tuple[store.EventRow, str]:
    event = store.find_event(tx, event_id)
    if event is None or not event.published:
        raise DomainError(ReasonCode.NOT_FOUND, 'Подію не знайдено.')
    entry_id = store.entry_of(tx, event_id, author_id)
    if entry_id is None:
        raise DomainError(ReasonCode.FORBIDDEN, 'Автор не зареєстрований у цій події.')
    return event, entry_id


class CatalogAccessService:
    def __init__(self, progress_reader: ProgressPort):
        self._progress = progress_reader

    def resolve_event_entry(self, event_id: str, author_id: str) -> str:
        with connect() as tx:
            _, entry_id = _published_membership(tx, event_id, author_id)
            return entry_id

    def resolve_access(self, task_id: str, author_id: str, received_at: datetime) -> TaskAccessContext:
        """Права та передумови на received_at. Вікно [start_at, end_at) перевіряє приймання за полями контексту."""
        with connect() as tx:
            task = store.find_task(tx, task_id)
            if task is None:
                raise DomainError(ReasonCode.NOT_FOUND, 'Завдання не знайдено.')
            event, entry_id = _published_membership(tx, task.event_id, author_id)
        solved = self._progress.get_solved_tasks(event.event_id, entry_id).solved_tasks
        return TaskAccessContext(
            event_id=event.event_id, task_id=task.task_id, entry_id=entry_id, author_id=author_id,
            start_at=event.start_at, end_at=event.end_at,
            access_status=task_access(task.unlock, event.window, frozenset(solved), received_at),
            module_key=event.module_key, checker_type=task.checker_type, checker_version=task.checker_version,
            config_version=task.config_version)


class TaskConfigReader:
    """Внутрішній доступ до закріпленого еталона; у відповіді API не потрапляє."""

    def get_config(self, task_id: str, config_version: int) -> StoredTaskConfig:
        with connect() as tx:
            row = tx.execute('SELECT checker_config_private FROM tasks WHERE task_id=%s AND config_version=%s',
                             (task_id, config_version)).fetchone()
        if row is None:
            raise DomainError(ReasonCode.NOT_FOUND, 'Конфігурацію завдання не знайдено.')
        return _STORED_CONFIG.validate_python(row[0])
