from __future__ import annotations

import re
from decimal import Decimal

from competition_engine.contracts import models as intake
from competition_engine.contracts import types as catalog
from competition_engine.modules.ctf.scoring import CtfScoringPolicy

_MAX_TEXT = 256
_MAX_DIGITS = 100
_DECIMAL = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE]([+-]?[0-9]+))?')
_FORMAT = ('Скінченне десяткове число з крапкою; можна вказати знак та експоненту від −100 до 100. '
           'До 256 символів, до 100 цифр окремо в цілій і дробовій частинах після нормалізації.')


def _canonical(text: str) -> str:
    # Спочатку обмежуємо вхід та експоненту, а вже потім розгортаємо запис без експоненти.
    match = _DECIMAL.fullmatch(text.strip()) if isinstance(text, str) and len(text) <= _MAX_TEXT else None
    if match is None or abs(int(match[1] or '0')) > _MAX_DIGITS:
        raise ValueError(_FORMAT)
    value = format(Decimal(match[0]), 'f')  # Конструктор із рядка точний, незалежно від decimal.Context.
    if '.' in value:
        value = value.rstrip('0').rstrip('.')
    whole, _, fraction = value.removeprefix('-').partition('.')
    if len(whole) > _MAX_DIGITS or len(fraction) > _MAX_DIGITS:
        raise ValueError(_FORMAT)
    return '0' if value == '-0' else value


def _tolerance(text: str) -> str:
    value = _canonical(text)
    if value.startswith('-'):
        raise ValueError('Абсолютний допуск не може бути від’ємним.')
    return value


def _units(canonical: str) -> int:
    # Спільна одиниця 10⁻¹⁰⁰: різниця біля межі допуску ніколи не округлюється.
    whole, _, fraction = canonical.partition('.')
    return int(whole + fraction.ljust(_MAX_DIGITS, '0'))


class NumericModule:
    """Числова відповідь з включним абсолютним допуском і тією самою політикою балів, що й CTF."""

    module_key = 'numeric'
    version = '1'
    checker_types = ['numeric_v1']
    checker_version = '1'
    config_schema = {
        '$schema': 'https://json-schema.org/draft/2020-12/schema',
        'type': 'object', 'required': ['expected_answer'], 'additionalProperties': False,
        'properties': {
            'expected_answer': {'type': 'string', 'minLength': 1, 'maxLength': _MAX_TEXT, 'writeOnly': True,
                                'pattern': rf'^\s*{_DECIMAL.pattern}\s*$', 'description': 'Приватний еталон. ' + _FORMAT},
            'absolute_tolerance': {'type': 'string', 'minLength': 1, 'maxLength': _MAX_TEXT, 'default': '0',
                                   'pattern': rf'^\s*{_DECIMAL.pattern}\s*$',
                                   'description': 'Невід’ємний абсолютний допуск. ' + _FORMAT},
        },
    }

    def __init__(self) -> None:
        self.scoring_policy = CtfScoringPolicy()

    def score(self, unique_solves: int, is_first: bool,
              scoring_config: intake.ScoringConfig | catalog.ScoringConfig) -> int:
        return self.scoring_policy.score(unique_solves, is_first, scoring_config)

    def build_task_config(
        self, task_id: str, config_version: int, checker_type: str, checker_version: str,
        checker_config: catalog.CheckerInput, scoring_config: catalog.ScoringConfig,
    ) -> catalog.NumericTaskConfig:
        if checker_type != 'numeric_v1' or checker_version != self.checker_version:
            raise ValueError('Модуль numeric підтримує лише numeric_v1 версії 1.')
        tolerance = checker_config.absolute_tolerance if 'absolute_tolerance' in checker_config.model_fields_set else '0'
        if tolerance is None:
            raise ValueError('Абсолютний допуск має бути десятковим числом.')
        return catalog.NumericTaskConfig(
            task_id=task_id, module_key=self.module_key, module_version=self.version,
            checker_type='numeric_v1', checker_version=checker_version, config_version=config_version,
            expected_value=_canonical(checker_config.expected_answer), absolute_tolerance=_tolerance(tolerance),
            scoring_config=scoring_config,
        )

    def _config_values(self, config: intake.StoredTaskConfig | catalog.StoredTaskConfig) -> tuple[str, str]:
        if (not isinstance(config, (intake.NumericTaskConfig, catalog.NumericTaskConfig))
                or config.module_key != self.module_key or config.module_version != self.version
                or config.checker_version != self.checker_version):
            raise ValueError('Несумісна конфігурація числового модуля.')
        return _canonical(config.expected_value), _tolerance(config.absolute_tolerance)

    def prepare_answer(self, answer: str, task_config: intake.StoredTaskConfig | catalog.StoredTaskConfig
                       ) -> intake.PreparedNumericAnswer | catalog.PreparedNumericAnswer:
        self._config_values(task_config)
        answer_type = (catalog.PreparedNumericAnswer if isinstance(task_config, catalog.NumericTaskConfig)
                       else intake.PreparedNumericAnswer)
        return answer_type(checker_type='numeric_v1', checker_version=self.checker_version, value=_canonical(answer))

    def check(self, answer: intake.PreparedAnswer | catalog.PreparedAnswer,
              task_config: intake.StoredTaskConfig | catalog.StoredTaskConfig) -> bool:
        expected, tolerance = self._config_values(task_config)
        if (not isinstance(answer, (catalog.PreparedNumericAnswer, intake.PreparedNumericAnswer))
                or answer.checker_version != self.checker_version):
            raise ValueError('Несумісна підготовлена відповідь числового модуля.')
        actual = _units(_canonical(answer.value))
        return abs(actual - _units(expected)) <= _units(tolerance)
