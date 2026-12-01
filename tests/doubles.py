"""Тестові підміни меж модулів (словник архітектури §6). Доступні лише в тестових профілях."""
import json
from pathlib import Path

from competition_engine.contracts.types import SolvedTaskSet

EXAMPLES = Path(__file__).resolve().parents[1] / 'examples'


class FixtureProgressReader:
    """ProgressPort для каталогу: готовий список solved_tasks замість заліку учасника 3."""

    def __init__(self, solved: dict[tuple[str, str], list[str]] | None = None):
        self._solved = {key: sorted(set(tasks)) for key, tasks in (solved or {}).items()}

    @classmethod
    def from_examples(cls, event_id: str | None = None, prefix: str = '') -> 'FixtureProgressReader':
        """solved_tasks зі сценаріїв catalog_cases, прив’язані до entry автора через members."""
        data = json.loads((EXAMPLES / 'Competition_Contract_Examples.json').read_text(encoding='utf-8'))
        event_id = event_id or data['event']['event_id']
        solved: dict[tuple[str, str], list[str]] = {}
        for case in data['catalog_cases']:
            entry = prefix + data['members'][case['user_id']]
            solved.setdefault((event_id, entry), []).extend(prefix + t for t in case['solved_tasks'])
        return cls(solved)

    def mark_solved(self, event_id: str, entry_id: str, task_id: str) -> None:
        tasks = set(self._solved.get((event_id, entry_id), []))
        tasks.add(task_id)
        self._solved[(event_id, entry_id)] = sorted(tasks)

    def get_solved_tasks(self, event_id: str, entry_id: str) -> SolvedTaskSet:
        return SolvedTaskSet(event_id=event_id, entry_id=entry_id,
                             solved_tasks=list(self._solved.get((event_id, entry_id), [])))
