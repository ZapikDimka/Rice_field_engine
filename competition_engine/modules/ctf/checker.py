from __future__ import annotations

import hashlib
import hmac

from competition_engine.config import Settings, get_settings
from competition_engine.contracts.enums import ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.contracts.models import (
    CtfTaskConfig,
    PreparedAnswer,
    PreparedCtfAnswer,
    StoredTaskConfig,
)


class ExactFlagChecker:
    """
    Перевірник CTF-прапорів за правилом exact_flag_v1 (об'єкт flag_checker).
    Нормалізація: UTF-8, strip() початкових/кінцевих пробілів і переведень рядка,
    збереження внутрішніх символів, чутливість до регістру.
    """

    supported_checker_type: str = "exact_flag_v1"
    supported_checker_version: str = "1.0.0"

    def __init__(
        self,
        hmac_key: str | None = None,
        default_key_version: str | None = None,
        settings: Settings | None = None,
    ) -> None:
        cfg = settings or get_settings()
        self._hmac_key = (hmac_key if hmac_key is not None else cfg.flag_hmac_key).encode("utf-8")
        self._default_key_version = (
            default_key_version if default_key_version is not None else cfg.flag_hmac_key_version
        )

    def normalize(self, raw_answer: str, checker_version: str = "1.0.0") -> str:
        if checker_version != self.supported_checker_version:
            raise CompetitionError(
                ReasonCode.INVALID_INPUT,
                f"Unsupported CTF checker_version: '{checker_version}'",
            )
        if not isinstance(raw_answer, str):
            raise CompetitionError(ReasonCode.INVALID_INPUT, "Answer must be a string")

        normalized = raw_answer.strip()
        if not normalized:
            raise CompetitionError(ReasonCode.INVALID_INPUT, "Answer cannot be empty")
        return normalized

    def compute_digest(self, normalized_answer: str) -> str:
        return hmac.new(
            self._hmac_key,
            normalized_answer.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def prepare_reference_digest(self, expected_answer: str, checker_version: str = "1.0.0") -> str:
        """Допоміжний метод для генерації еталонного відбитка конфігурації завдання."""
        normalized = self.normalize(expected_answer, checker_version=checker_version)
        return self.compute_digest(normalized)

    def prepare_answer(
        self,
        answer: str,
        task_config: StoredTaskConfig,
    ) -> PreparedCtfAnswer:
        if not isinstance(task_config, CtfTaskConfig):
            raise CompetitionError(
                ReasonCode.INVALID_INPUT,
                f"Expected CtfTaskConfig, got '{task_config.checker_type}'",
            )
        if task_config.checker_type != self.supported_checker_type:
            raise CompetitionError(
                ReasonCode.INVALID_INPUT,
                f"Unsupported checker_type: '{task_config.checker_type}'",
            )

        normalized = self.normalize(answer, checker_version=task_config.checker_version)
        digest = self.compute_digest(normalized)

        return PreparedCtfAnswer(
            checker_type="exact_flag_v1",
            checker_version=task_config.checker_version,
            key_version=task_config.key_version or self._default_key_version,
            digest=digest,
        )

    def check(
        self,
        answer: PreparedAnswer,
        task_config: StoredTaskConfig,
    ) -> bool:
        if not isinstance(answer, PreparedCtfAnswer):
            raise ValueError(
                f"ExactFlagChecker requires PreparedCtfAnswer, got {type(answer).__name__}"
            )
        if not isinstance(task_config, CtfTaskConfig):
            raise ValueError(
                f"ExactFlagChecker requires CtfTaskConfig, got {type(task_config).__name__}"
            )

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