"""Контракт довіреного тематичного модуля (ТЗ §9). Для CTF перевірка й залік мають різних власників."""

from typing import Protocol

from .types import CheckerInput, PreparedAnswer, ScoringConfig, StoredTaskConfig


class CompetitionModule(Protocol):
    module_key: str
    version: str
    checker_types: list[str]
    checker_version: str
    config_schema: dict

    def prepare_answer(self, answer: str, task_config: StoredTaskConfig) -> PreparedAnswer: ...

    def check(self, answer: PreparedAnswer, task_config: StoredTaskConfig) -> bool: ...

    def score(self, unique_solves: int, is_first: bool, scoring_config: ScoringConfig) -> int: ...

    def build_task_config(self, task_id: str, config_version: int, checker_type: str, checker_version: str,
                          checker_config: CheckerInput, scoring_config: ScoringConfig) -> StoredTaskConfig:
        """Доповнення словника: перетворює введений організатором еталон на приватну конфігурацію.

        Сирий еталон далі ніде не зберігається; каталог пише лише результат у tasks.checker_config_private.
        """
        ...
