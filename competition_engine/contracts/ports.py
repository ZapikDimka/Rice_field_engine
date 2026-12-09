from datetime import datetime
from typing import Protocol

from .transaction import Transaction
from .types import ApplyResult, CheckedSubmission, SolvedTaskSet, TaskAccessContext


class CatalogAccessPort(Protocol):
    def resolve_access(self, task_id: str, author_id: str, received_at: datetime) -> TaskAccessContext: ...
    def resolve_event_entry(self, event_id: str, author_id: str) -> str: ...


class CheckedFactSink(Protocol):
    def apply_checked(self, fact: CheckedSubmission, tx: Transaction) -> ApplyResult: ...


class ProgressPort(Protocol):
    def get_solved_tasks(self, event_id: str, entry_id: str) -> SolvedTaskSet: ...
