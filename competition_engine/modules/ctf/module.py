from __future__ import annotations

from typing import Any, Protocol

from competition_engine.contracts import models as intake
from competition_engine.contracts import types as catalog
from competition_engine.modules.ctf.checker import CHECKER_TYPE, CHECKER_VERSION, ExactFlagChecker, flag_checker
from competition_engine.modules.ctf.scoring import CtfScoringPolicy

MODULE_KEY = "ctf"
MODULE_VERSION = "1"  # Версія модуля у закріплених записах каталогу.

DEFAULT_CTF_FIRST_POINTS = 120
DEFAULT_CTF_BASE_POINTS = 100
DEFAULT_CTF_DECAY = 1
DEFAULT_CTF_FLOOR = 1
DEFAULT_SCORING = catalog.ScoringConfig(
    first_points=DEFAULT_CTF_FIRST_POINTS, base_points=DEFAULT_CTF_BASE_POINTS,
    decay=DEFAULT_CTF_DECAY, floor=DEFAULT_CTF_FLOOR,
)


class ScoringPolicyPort(Protocol):
    def score(
        self,
        unique_solves: int,
        is_first: bool,
        scoring_config: intake.ScoringConfig | catalog.ScoringConfig,
    ) -> int:
        ...


CTF_CONFIG_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["expected_answer"],
    "properties": {
        "expected_answer": {
            "type": "string",
            "minLength": 1,
            "writeOnly": True,
            "description": "Еталонний прапор CTF (наприклад, CTF{...})",
        }
    },
    "additionalProperties": False,
}


class CtfModule:
    """Адаптер тематичного модуля під ключем 'ctf' (об'єкт ctf_module)."""

    module_key: str = MODULE_KEY
    version: str = MODULE_VERSION
    checker_types: list[str] = [CHECKER_TYPE]
    checker_version: str = CHECKER_VERSION
    config_schema: dict[str, Any] = CTF_CONFIG_SCHEMA

    def __init__(
        self,
        checker: ExactFlagChecker | None = None,
        scoring_policy: ScoringPolicyPort | None = None,
        *,
        scoring: ScoringPolicyPort | None = None,
    ) -> None:
        self.checker = checker if checker is not None else flag_checker
        if scoring_policy is not None and scoring is not None:
            raise ValueError("Specify only one scoring policy")
        policy = scoring if scoring is not None else scoring_policy
        self.scoring_policy = policy if policy is not None else CtfScoringPolicy()

    def prepare_answer(
        self,
        answer: str,
        task_config: intake.StoredTaskConfig | catalog.StoredTaskConfig,
    ) -> intake.PreparedCtfAnswer | catalog.PreparedCtfAnswer:
        return self.checker.prepare_answer(answer=answer, task_config=task_config)

    def check(
        self,
        answer: intake.PreparedAnswer | catalog.PreparedAnswer,
        task_config: intake.StoredTaskConfig | catalog.StoredTaskConfig,
    ) -> bool:
        return self.checker.check(answer=answer, task_config=task_config)

    def score(
        self,
        unique_solves: int,
        is_first: bool,
        scoring_config: intake.ScoringConfig | catalog.ScoringConfig,
    ) -> int:
        return self.scoring_policy.score(
            unique_solves=unique_solves,
            is_first=is_first,
            scoring_config=scoring_config,
        )

    def build_task_config(
        self, task_id: str, config_version: int, checker_type: str, checker_version: str,
        checker_config: catalog.CheckerInput, scoring_config: catalog.ScoringConfig,
    ) -> catalog.CtfTaskConfig:
        if checker_type != CHECKER_TYPE or checker_version != CHECKER_VERSION:
            raise ValueError(f"Модуль ctf підтримує лише {CHECKER_TYPE} версії {CHECKER_VERSION}")
        if checker_config.absolute_tolerance is not None:
            raise ValueError("absolute_tolerance не застосовується до exact_flag_v1")
        key_version, digest = self.checker.reference_digest(checker_config.expected_answer)
        return catalog.CtfTaskConfig(
            task_id=task_id, module_key=self.module_key, module_version=self.version,
            checker_type=CHECKER_TYPE, checker_version=checker_version, config_version=config_version,
            reference_digest=digest, key_version=key_version, scoring_config=scoring_config,
        )


ctf_module = CtfModule()