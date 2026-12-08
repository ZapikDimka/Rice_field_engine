from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from competition_engine.contracts.models import (
    PreparedAnswer,
    ScoringConfig,
    StoredTaskConfig,
)


@runtime_checkable
class CompetitionModule(Protocol):
    """Контракт довіреного тематичного модуля."""

    module_key: str
    version: str
    checker_types: list[str]
    config_schema: dict[str, Any]

    def prepare_answer(
        self,
        answer: str,
        task_config: StoredTaskConfig,
    ) -> PreparedAnswer:
        ...

    def check(
        self,
        answer: PreparedAnswer,
        task_config: StoredTaskConfig,
    ) -> bool:
        ...

    def score(
        self,
        unique_solves: int,
        is_first: bool,
        scoring_config: ScoringConfig,
    ) -> int:
        ...