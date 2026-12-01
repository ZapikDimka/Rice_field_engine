"""Читання рядків каталогу. Усі функції працюють у переданій транзакції."""
from dataclasses import dataclass
from datetime import datetime

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.transaction import Transaction
from competition_engine.contracts.types import (
    EventMode, EventState, EventView, ReasonCode, ScoringConfig, TaskAdminView, UnlockRule,
)
from .rules import EventWindow, UnlockSpec, effective_state

_EVENT_COLS = ('event_id, owner_id, title, description, mode, timezone, start_at, end_at, module_key, '
               'config_version, state, published_at, module_version')
_TASK_COLS = ('task_id, event_id, track_id, title, statement, unlock_rule, opens_at, prerequisite_task_id, '
              'checker_type, checker_version, scoring_config, config_version')


@dataclass(frozen=True)
class EventRow:
    event_id: str
    owner_id: str
    title: str
    description: str
    mode: EventMode
    timezone: str
    start_at: datetime
    end_at: datetime
    module_key: str
    config_version: int
    state: EventState
    published_at: datetime | None
    module_version: str

    @property
    def published(self) -> bool:
        return self.published_at is not None

    @property
    def window(self) -> EventWindow:
        return EventWindow(self.start_at, self.end_at, self.published)

    def view(self, at: datetime) -> EventView:
        return EventView(event_id=self.event_id, title=self.title, description=self.description,
                         start_at=self.start_at, end_at=self.end_at, timezone=self.timezone, mode=self.mode,
                         state=effective_state(self.state, self.start_at, self.end_at, at),
                         module_key=self.module_key, config_version=self.config_version,
                         module_version=self.module_version)


@dataclass(frozen=True)
class TaskRow:
    task_id: str
    event_id: str
    track_id: str
    title: str
    statement: str
    unlock_rule: UnlockRule
    opens_at: datetime | None
    prerequisite_task_id: str | None
    checker_type: str
    checker_version: str
    scoring_config: dict
    config_version: int

    @property
    def unlock(self) -> UnlockSpec:
        return UnlockSpec(self.task_id, self.unlock_rule, self.opens_at, self.prerequisite_task_id)

    def admin_view(self) -> TaskAdminView:
        return TaskAdminView(task_id=self.task_id, event_id=self.event_id, track_id=self.track_id,
                             title=self.title, statement=self.statement, unlock_rule=self.unlock_rule,
                             opens_at=self.opens_at, prerequisite_task_id=self.prerequisite_task_id,
                             checker_type=self.checker_type, checker_version=self.checker_version,
                             scoring_config=ScoringConfig.model_validate(self.scoring_config))


def _event(row) -> EventRow:
    return EventRow(*row[:4], EventMode(row[4]), *row[5:10], EventState(row[10]), *row[11:])


def _task(row) -> TaskRow:
    return TaskRow(*row[:5], UnlockRule(row[5]), *row[6:])


def find_event(tx: Transaction, event_id: str, *, lock: bool = False) -> EventRow | None:
    row = tx.execute(f'SELECT {_EVENT_COLS} FROM events WHERE event_id=%s' + (' FOR UPDATE' if lock else ''),
                     (event_id,)).fetchone()
    return _event(row) if row else None


def list_events(tx: Transaction, viewer_id: str | None) -> list[EventRow]:
    rows = tx.execute(f'''SELECT {_EVENT_COLS} FROM events
                          WHERE published_at IS NOT NULL OR owner_id=%s
                          ORDER BY start_at, event_id''', (viewer_id,)).fetchall()
    return [_event(r) for r in rows]


def visible_event(tx: Transaction, event_id: str, viewer_id: str | None, *, lock: bool = False) -> EventRow:
    """Чернетку бачить лише власник; для інших вона не існує (404, а не 403)."""
    event = find_event(tx, event_id, lock=lock)
    if event is None or (not event.published and event.owner_id != viewer_id):
        raise DomainError(ReasonCode.NOT_FOUND, 'Подію не знайдено.')
    return event


def owned_event(tx: Transaction, event_id: str, owner_id: str, *, lock: bool = False) -> EventRow:
    event = visible_event(tx, event_id, owner_id, lock=lock)
    if event.owner_id != owner_id:
        raise DomainError(ReasonCode.FORBIDDEN, 'Змінювати подію може лише її власник.')
    return event


def find_task(tx: Transaction, task_id: str) -> TaskRow | None:
    row = tx.execute(f'SELECT {_TASK_COLS} FROM tasks WHERE task_id=%s', (task_id,)).fetchone()
    return _task(row) if row else None


def list_tasks(tx: Transaction, event_id: str) -> list[TaskRow]:
    rows = tx.execute(f'''SELECT {', '.join('t.' + c for c in _TASK_COLS.split(', '))}
                          FROM tasks t JOIN tracks r USING (event_id, track_id)
                          WHERE t.event_id=%s ORDER BY r.sort_order, r.track_id, t.task_id''',
                      (event_id,)).fetchall()
    return [_task(r) for r in rows]


def entry_of(tx: Transaction, event_id: str, user_id: str) -> str | None:
    row = tx.execute('SELECT entry_id FROM memberships WHERE event_id=%s AND user_id=%s',
                     (event_id, user_id)).fetchone()
    return row[0] if row else None


def task_stats(tx: Transaction, event_id: str) -> dict[str, tuple[int, int]]:
    """task_id → (unique_solves, ordinary_value) з таблиці заліку учасника 3; немає рядка — 0/0."""
    rows = tx.execute('SELECT task_id, unique_solves, ordinary_value FROM task_scores WHERE event_id=%s',
                      (event_id,)).fetchall()
    return {r[0]: (int(r[1]), int(r[2])) for r in rows}
