from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from competition_engine.contracts import models as intake
from competition_engine.contracts import types as catalog


@runtime_checkable
class CompetitionModule(Protocol):
    """Контракт довіреного тематичного модуля."""

    module_key: str
    version: str
    checker_types: list[str]
    checker_version: str
    config_schema: dict[str, Any]

    def prepare_answer(
        self,
        answer: str,
        task_config: intake.StoredTaskConfig | catalog.StoredTaskConfig,
    ) -> intake.PreparedAnswer | catalog.PreparedAnswer:
        ...

    def check(
        self,
        answer: intake.PreparedAnswer | catalog.PreparedAnswer,
        task_config: intake.StoredTaskConfig | catalog.StoredTaskConfig,
    ) -> bool:
        ...

    def score(
        self,
        unique_solves: int,
        is_first: bool,
        scoring_config: intake.ScoringConfig | catalog.ScoringConfig,
    ) -> int:
        ...

    def build_task_config(
        self, task_id: str, config_version: int, checker_type: str, checker_version: str,
        checker_config: catalog.CheckerInput, scoring_config: catalog.ScoringConfig,
    ) -> catalog.StoredTaskConfig:
        """Перетворити введений організатором еталон на приватну конфігурацію."""
        ...