"""Чисті правила каталогу: відкриття завдань, похідний стан події, цикли передумов.

Без БД і без годинника — момент `at` завжди передається явно, тож T02/T04 відтворювані.
"""
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime

from competition_engine.contracts.types import AccessStatus, EventState, UnlockRule


@dataclass(frozen=True)
class EventWindow:
    start_at: datetime
    end_at: datetime
    published: bool


@dataclass(frozen=True)
class UnlockSpec:
    task_id: str
    unlock_rule: UnlockRule
    opens_at: datetime | None
    prerequisite_task_id: str | None


def task_access(task: UnlockSpec, event: EventWindow, solved_tasks: Collection[str], at: datetime) -> AccessStatus:
    """Чи відкрите завдання для учасника заліку в момент at.

    Вікно змагання [start_at, end_at): до старту закрито все. Після фінішу умова лишається
    доступною для читання; заборону нових спроб і посилань перевіряють за end_at окремо.
    """
    if not event.published or at < event.start_at:
        return AccessStatus.LOCKED
    rule = UnlockRule(task.unlock_rule)
    if rule == UnlockRule.AT_START:
        is_open = True
    elif rule == UnlockRule.AT_TIME:
        is_open = task.opens_at is not None and at >= task.opens_at  # межа включна
    else:
        is_open = task.prerequisite_task_id in solved_tasks
    return AccessStatus.OPEN if is_open else AccessStatus.LOCKED


def effective_state(stored: EventState, start_at: datetime, end_at: datetime, at: datetime) -> EventState:
    """Стан для показу. draft/finalizing/finished зберігаються явно, решта випливає з часу."""
    stored = EventState(stored)
    if stored in (EventState.DRAFT, EventState.FINALIZING, EventState.FINISHED):
        return stored
    if at < start_at:
        return EventState.SCHEDULED
    if at < end_at:
        return EventState.LIVE
    return EventState.FINALIZING


def find_cycle(prerequisites: Mapping[str, str | None]) -> list[str] | None:
    """Перший цикл у графі «завдання → попередник» (один попередник на завдання) або None."""
    done: set[str] = set()
    for start in sorted(prerequisites):
        path: list[str] = []
        seen: dict[str, int] = {}
        node: str | None = start
        while node is not None and node not in done:
            if node in seen:
                return path[seen[node]:] + [node]
            seen[node] = len(path)
            path.append(node)
            node = prerequisites.get(node)
        done.update(path)
    return None
