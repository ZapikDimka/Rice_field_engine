from __future__ import annotations

from typing import Any, Protocol

from competition_engine.contracts.models import (
    PreparedAnswer,
    PreparedCtfAnswer,
    ScoringConfig,
    StoredTaskConfig,
)
from competition_engine.modules.ctf.checker import ExactFlagChecker, flag_checker


class ScoringPolicyPort(Protocol):
    def score(
        self,
        unique_solves: int,
        is_first: bool,
        scoring_config: ScoringConfig,
    ) -> int:
        ...


class _DefaultCtfScoringFallback:
    """
    Автономна реалізація формули CTF з розділу 5 ТЗ для роботи без коду Учасника 3:
    - N == 0 -> 0
    - is_first -> first_points
    - N >= 2 -> max(floor, base_points - decay * (N - 2))
    """

    def score(
        self,
        unique_solves: int,
        is_first: bool,
        scoring_config: ScoringConfig,
    ) -> int:
        if unique_solves <= 0:
            return 0
        if is_first:
            return scoring_config.first_points
        if unique_solves == 1:
            return scoring_config.base_points
        dynamic = scoring_config.base_points - scoring_config.decay * (unique_solves - 2)
        return max(scoring_config.floor, dynamic)


CTF_CONFIG_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["expected_answer"],
    "properties": {
        "expected_answer": {
            "type": "string",
            "minLength": 1,
            "description": "Еталонний прапор CTF (наприклад, CTF{...})",
        }
    },
    "additionalProperties": False,
}


class CtfModule:
    """Адаптер тематичного модуля під ключем 'ctf' (об'єкт ctf_module)."""

    module_key: str = "ctf"
    version: str = "1.0.0"
    checker_types: list[str] = ["exact_flag_v1"]
    config_schema: dict[str, Any] = CTF_CONFIG_SCHEMA

    def __init__(
        self,
        checker: ExactFlagChecker | None = None,
        scoring_policy: ScoringPolicyPort | None = None,
    ) -> None:
        self.checker = checker or flag_checker
        if scoring_policy is not None:
            self.scoring_policy = scoring_policy
        else:
            try:
                from competition_engine.modules.ctf.scoring import ctf_scoring  # type: ignore

                self.scoring_policy = ctf_scoring
            except ImportError:
                self.scoring_policy = _DefaultCtfScoringFallback()

    def prepare_answer(
        self,
        answer: str,
        task_config: StoredTaskConfig,
    ) -> PreparedCtfAnswer:
        return self.checker.prepare_answer(answer=answer, task_config=task_config)

    def check(
        self,
        answer: PreparedAnswer,
        task_config: StoredTaskConfig,
    ) -> bool:
        return self.checker.check(answer=answer, task_config=task_config)

    def score(
        self,
        unique_solves: int,
        is_first: bool,
        scoring_config: ScoringConfig,
    ) -> int:
        return self.scoring_policy.score(
            unique_solves=unique_solves,
            is_first=is_first,
            scoring_config=scoring_config,
        )


ctf_module = CtfModule()