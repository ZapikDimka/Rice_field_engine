from __future__ import annotations

import hashlib
import hmac
import os

from competition_engine.config import Settings, get_settings
from competition_engine.contracts.enums import ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.contracts import models as intake
from competition_engine.contracts import types as catalog

CHECKER_TYPE = "exact_flag_v1"
# Обидва закріплені ідентифікатори означають однакові нормалізацію і HMAC.
CHECKER_VERSION = "1"  # опубліковані конфігурації каталогу
INTAKE_CHECKER_VERSION = "1.0.0"


def normalize_flag(answer: str) -> str:
    if not isinstance(answer, str):
        raise ValueError("Answer must be a string")
    normalized = answer.strip()
    if not normalized:
        raise ValueError("Answer cannot be empty")
    return normalized


class ExactFlagChecker:
    """
    Перевірник CTF-прапорів за правилом exact_flag_v1 (об'єкт flag_checker).
    Нормалізація: UTF-8, strip() початкових/кінцевих пробілів і переведень рядка,
    збереження внутрішніх символів, чутливість до регістру.
    """

    checker_type = supported_checker_type = CHECKER_TYPE
    checker_version = CHECKER_VERSION
    supported_checker_version = INTAKE_CHECKER_VERSION

    def __init__(
        self,
        keys: dict[str, bytes] | str | None = None,
        current_key_version: str | None = None,
        settings: Settings | None = None,
        *,
        hmac_key: str | None = None,
        default_key_version: str | None = None,
    ) -> None:
        # У intake перші два позиційні аргументи — текстовий ключ і його версія,
        # у каталозі — набір ключів за версіями й активна версія для нових завдань.
        if isinstance(keys, str):
            hmac_key, keys = keys, None
        if hmac_key is not None or settings is not None or default_key_version is not None:
            if keys is not None:
                raise ValueError("Specify a keyring or intake settings, not both")
            current_key_version = (default_key_version or current_key_version
                                   or (settings or get_settings()).flag_hmac_key_version)
            raw = hmac_key if hmac_key is not None else (settings or get_settings()).flag_hmac_key
            keys = {current_key_version: raw.encode("utf-8")}

        self._keys = keys
        self._current = current_key_version or (next(iter(keys), None) if keys else None)

    def _resolve_key(self, checker_version: str, key_version: str | None = None) -> tuple[str, bytes]:
        if self._keys is not None:
            version = key_version or self._current
            key = self._keys.get(version) if version is not None else None
        else:
            # Не завантажуємо intake Settings під час імпорту чи в профілі catalog:
            # у каталозі немає неявного секрету, а типова версія ключа — «1».
            if checker_version == CHECKER_VERSION:
                current = os.getenv("FLAG_HMAC_KEY_VERSION", "1")
                raw = os.getenv("FLAG_HMAC_KEY")
            else:
                cfg = get_settings()
                current, raw = cfg.flag_hmac_key_version, cfg.flag_hmac_key
            version = key_version or current
            key = raw.encode("utf-8") if raw and version == current else None
        if not key or version is None:
            raise RuntimeError(f"Немає FLAG_HMAC_KEY для версії {version}" if version else "FLAG_HMAC_KEY не задано")
        return version, key

    def normalize(self, raw_answer: str, checker_version: str = INTAKE_CHECKER_VERSION) -> str:
        if checker_version not in (CHECKER_VERSION, INTAKE_CHECKER_VERSION):
            raise CompetitionError(
                ReasonCode.INVALID_INPUT,
                f"Unsupported CTF checker_version: '{checker_version}'",
            )
        try:
            return normalize_flag(raw_answer)
        except ValueError as exc:
            raise CompetitionError(ReasonCode.INVALID_INPUT, str(exc)) from exc

    @staticmethod
    def _digest(key: bytes, normalized_answer: str) -> str:
        return hmac.new(key, normalized_answer.encode("utf-8"), hashlib.sha256).hexdigest()

    def compute_digest(self, normalized_answer: str) -> str:
        _, key = self._resolve_key(INTAKE_CHECKER_VERSION)
        return self._digest(key, normalized_answer)

    def prepare_reference_digest(self, expected_answer: str, checker_version: str = INTAKE_CHECKER_VERSION) -> str:
        """Допоміжний метод для генерації еталонного відбитка конфігурації завдання."""
        normalized = self.normalize(expected_answer, checker_version=checker_version)
        _, key = self._resolve_key(checker_version)
        return self._digest(key, normalized)

    def reference_digest(self, expected_answer: str) -> tuple[str, str]:
        """Закріплює активний ключ каталогу разом з відбитком нового еталона."""
        version, key = self._resolve_key(CHECKER_VERSION)
        return version, self._digest(key, normalize_flag(expected_answer))

    def prepare_answer(
        self,
        answer: str,
        task_config: intake.StoredTaskConfig | catalog.StoredTaskConfig,
    ) -> intake.PreparedCtfAnswer | catalog.PreparedCtfAnswer:
        if not isinstance(task_config, (intake.CtfTaskConfig, catalog.CtfTaskConfig)):
            raise CompetitionError(
                ReasonCode.INVALID_INPUT,
                f"Expected CtfTaskConfig, got '{task_config.checker_type}'",
            )
        if task_config.checker_type != self.supported_checker_type:
            raise CompetitionError(
                ReasonCode.INVALID_INPUT,
                f"Unsupported checker_type: '{task_config.checker_type}'",
            )

        if isinstance(task_config, catalog.CtfTaskConfig):
            if task_config.checker_version != CHECKER_VERSION:
                raise ValueError(f"Unsupported catalog CTF checker_version: '{task_config.checker_version}'")
            normalized = normalize_flag(answer)
            answer_type = catalog.PreparedCtfAnswer
        else:
            normalized = self.normalize(answer, task_config.checker_version)
            answer_type = intake.PreparedCtfAnswer
        version, key = self._resolve_key(task_config.checker_version, task_config.key_version)
        digest = self._digest(key, normalized)

        return answer_type(
            checker_type=CHECKER_TYPE,
            checker_version=task_config.checker_version,
            key_version=version,
            digest=digest,
        )

    def check(
        self,
        answer: intake.PreparedAnswer | catalog.PreparedAnswer,
        task_config: intake.StoredTaskConfig | catalog.StoredTaskConfig,
    ) -> bool:
        if not isinstance(answer, (intake.PreparedCtfAnswer, catalog.PreparedCtfAnswer)):
            raise ValueError(
                f"ExactFlagChecker requires PreparedCtfAnswer, got {type(answer).__name__}"
            )
        if not isinstance(task_config, (intake.CtfTaskConfig, catalog.CtfTaskConfig)):
            raise ValueError(
                f"ExactFlagChecker requires CtfTaskConfig, got {type(task_config).__name__}"
            )

        # Каталог повертає False за невідповідності, intake сигналізує воркеру
        # про несумісність закріплених метаданих, а не про хибну відповідь.
        if isinstance(task_config, catalog.CtfTaskConfig):
            if answer.checker_version != task_config.checker_version or answer.key_version != task_config.key_version:
                return False
        if answer.checker_type != task_config.checker_type:
            raise ValueError(
                f"Checker type mismatch: answer={answer.checker_type}, config={task_config.checker_type}"
            )
        if answer.checker_version != task_config.checker_version:
            raise ValueError(
                f"Checker version mismatch: answer={answer.checker_version}, config={task_config.checker_version}"
            )
        if answer.key_version != task_config.key_version:
            raise ValueError(
                f"HMAC key version mismatch: answer={answer.key_version}, config={task_config.key_version}"
            )

        return hmac.compare_digest(answer.digest, task_config.reference_digest)


flag_checker = ExactFlagChecker()