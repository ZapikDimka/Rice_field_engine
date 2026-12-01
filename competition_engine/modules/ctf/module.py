"""CtfModule: адаптер під ключем ctf — перевірка учасника 2 та формула учасника 3."""

from competition_engine.contracts.types import (
    CheckerInput, CtfTaskConfig, PreparedCtfAnswer, ScoringConfig,
)
from .checker import CHECKER_TYPE, CHECKER_VERSION, ExactFlagChecker
from .scoring import CtfScoringPolicy

MODULE_KEY = 'ctf'
MODULE_VERSION = '1'


class CtfModule:
    module_key = MODULE_KEY
    version = MODULE_VERSION
    checker_types = [CHECKER_TYPE]
    checker_version = CHECKER_VERSION
    # Схема форми налаштувань завдання в панелі організатора.
    config_schema = {
        'type': 'object',
        'properties': {
            'expected_answer': {'type': 'string', 'minLength': 1, 'writeOnly': True,
                                'description': 'Прапор. Регістр важливий, пробіли по краях ігноруються.'},
        },
        'required': ['expected_answer'],
        'additionalProperties': False,
    }

    def __init__(self, checker: ExactFlagChecker | None = None, scoring: CtfScoringPolicy | None = None):
        self._checker = checker if checker is not None else ExactFlagChecker()
        self._scoring = scoring if scoring is not None else CtfScoringPolicy()

    def prepare_answer(self, answer: str, task_config: CtfTaskConfig) -> PreparedCtfAnswer:
        return self._checker.prepare_answer(answer, task_config)

    def check(self, answer: PreparedCtfAnswer, task_config: CtfTaskConfig) -> bool:
        return self._checker.check(answer, task_config)

    def score(self, unique_solves: int, is_first: bool, scoring_config: ScoringConfig) -> int:
        return self._scoring.score(unique_solves, is_first, scoring_config)

    def build_task_config(self, task_id: str, config_version: int, checker_type: str, checker_version: str,
                          checker_config: CheckerInput, scoring_config: ScoringConfig) -> CtfTaskConfig:
        if checker_type != CHECKER_TYPE or checker_version != CHECKER_VERSION:
            raise ValueError(f'Модуль ctf підтримує лише {CHECKER_TYPE} версії {CHECKER_VERSION}')
        if checker_config.absolute_tolerance is not None:
            raise ValueError('absolute_tolerance не застосовується до exact_flag_v1')
        key_version, digest = self._checker.reference_digest(checker_config.expected_answer)
        return CtfTaskConfig(task_id=task_id, module_key=MODULE_KEY, module_version=MODULE_VERSION,
                             checker_type=CHECKER_TYPE, checker_version=CHECKER_VERSION,
                             config_version=config_version, reference_digest=digest,
                             key_version=key_version, scoring_config=scoring_config)


# Константи базового профілю (словник §10): політика за замовчуванням для форми організатора.
DEFAULT_CTF_FIRST_POINTS = 120
DEFAULT_CTF_BASE_POINTS = 100
DEFAULT_CTF_DECAY = 1
DEFAULT_CTF_FLOOR = 1
DEFAULT_SCORING = ScoringConfig(first_points=DEFAULT_CTF_FIRST_POINTS, base_points=DEFAULT_CTF_BASE_POINTS,
                                decay=DEFAULT_CTF_DECAY, floor=DEFAULT_CTF_FLOOR)
