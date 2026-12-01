"""ExactFlagChecker — ТИМЧАСОВА реалізація учасника 1 до готової версії учасника 2.

Каталог потребує лише prepare_answer/reference_digest, щоб зберегти еталонний відбиток.
Правило нормалізації exact_flag_v1 (ТЗ §17): регістр зберігається, початкові й кінцеві
пробільні символи та переведення рядка вилучаються, внутрішні символи не змінюються,
кодування UTF-8. Це те саме .strip(), яким tools/check_contracts.py рахує еталон фікстури.
Учасник 2 замінює файл своєю версією; якщо правило зміниться — перезапустити seed на чистій БД.
"""

import hmac
import os
from hashlib import sha256

from competition_engine.contracts.types import CtfTaskConfig, PreparedCtfAnswer

CHECKER_TYPE = 'exact_flag_v1'
CHECKER_VERSION = '1'


def normalize_flag(answer: str) -> str:
    value = answer.strip()
    if not value:
        raise ValueError('Порожня відповідь')
    return value


class ExactFlagChecker:
    checker_type = CHECKER_TYPE
    checker_version = CHECKER_VERSION

    def __init__(self, keys: dict[str, bytes] | None = None, current_key_version: str | None = None):
        if keys is None:
            version = os.getenv('FLAG_HMAC_KEY_VERSION', '1')
            raw = os.getenv('FLAG_HMAC_KEY')
            keys = {version: raw.encode('utf-8')} if raw else {}
            current_key_version = version
        self._keys = keys
        self._current = current_key_version or next(iter(keys), None)

    def _digest(self, answer: str, key_version: str) -> str:
        key = self._keys.get(key_version)
        if not key:
            raise RuntimeError(f'Немає FLAG_HMAC_KEY для версії {key_version}')
        return hmac.new(key, normalize_flag(answer).encode('utf-8'), sha256).hexdigest()

    def reference_digest(self, expected_answer: str) -> tuple[str, str]:
        """(key_version, digest) еталона для нової конфігурації завдання."""
        if self._current is None:
            raise RuntimeError('FLAG_HMAC_KEY не задано')
        return self._current, self._digest(expected_answer, self._current)

    def prepare_answer(self, answer: str, task_config: CtfTaskConfig) -> PreparedCtfAnswer:
        return PreparedCtfAnswer(checker_type=CHECKER_TYPE, checker_version=task_config.checker_version,
                                 key_version=task_config.key_version,
                                 digest=self._digest(answer, task_config.key_version))

    def check(self, answer: PreparedCtfAnswer, task_config: CtfTaskConfig) -> bool:
        return (answer.checker_version == task_config.checker_version
                and answer.key_version == task_config.key_version
                and hmac.compare_digest(answer.digest, task_config.reference_digest))
