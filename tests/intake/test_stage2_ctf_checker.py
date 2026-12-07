from __future__ import annotations

import json

import pytest

from competition_engine.contracts.enums import ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.contracts.models import CtfTaskConfig, ScoringConfig
from competition_engine.modules.ctf.checker import ExactFlagChecker
from competition_engine.modules.ctf.module import CtfModule
from tests.doubles import FixtureTaskConfigReader, build_default_contract_fixture


def _build_task_config(
    checker: ExactFlagChecker,
    expected_flag: str = "CTF{reverse_alpha_1}",
    key_version: str = "v1",
    checker_version: str = "1.0.0",
) -> CtfTaskConfig:
    return CtfTaskConfig(
        task_id="T1",
        config_version=1,
        checker_version=checker_version,
        reference_digest=checker.prepare_reference_digest(expected_flag),
        key_version=key_version,
        scoring_config=ScoringConfig(first_points=120, base_points=100, decay=1, floor=1),
    )


def test_exact_flag_v1_normalization_and_matching() -> None:
    checker = ExactFlagChecker(hmac_key="test-secret-key", default_key_version="v1")
    cfg = _build_task_config(checker, expected_flag="CTF{inner space_UTF8_тест}")

    # Точний збіг
    prep_exact = checker.prepare_answer("CTF{inner space_UTF8_тест}", cfg)
    assert checker.check(prep_exact, cfg) is True

    # Початкові та кінцеві пробіли / переведення рядка видаляються, внутрішні зберігаються
    prep_padded = checker.prepare_answer("  \n\tCTF{inner space_UTF8_тест}\r\n  ", cfg)
    assert checker.check(prep_padded, cfg) is True

    # Зміна внутрішнього пробілу -> хибний прапор
    prep_broken_inner = checker.prepare_answer("CTF{innerspace_UTF8_тест}", cfg)
    assert checker.check(prep_broken_inner, cfg) is False

    # Чутливість до регістру -> хибний прапор
    prep_wrong_case = checker.prepare_answer("ctf{inner space_UTF8_тест}", cfg)
    assert checker.check(prep_wrong_case, cfg) is False


def test_raw_flag_not_leaked_in_prepared_answer() -> None:
    checker = ExactFlagChecker(hmac_key="test-secret-key", default_key_version="v1")
    secret_flag = "CTF{super_secret_flag_value}"
    cfg = _build_task_config(checker, expected_flag=secret_flag)

    prepared = checker.prepare_answer(secret_flag, cfg)
    serialized = json.dumps(prepared.model_dump(mode="json"))

    assert secret_flag not in serialized
    assert len(prepared.digest) == 64


@pytest.mark.parametrize("empty_input", ["", "   ", "\n\t\r\n"])
def test_empty_answer_rejected_with_invalid_input(empty_input: str) -> None:
    checker = ExactFlagChecker(hmac_key="test-secret-key", default_key_version="v1")
    cfg = _build_task_config(checker)

    with pytest.raises(CompetitionError) as exc_info:
        checker.prepare_answer(empty_input, cfg)

    assert exc_info.value.reason_code == ReasonCode.INVALID_INPUT
    assert exc_info.value.status_code == 422


def test_key_version_mismatch_raises_value_error() -> None:
    checker = ExactFlagChecker(hmac_key="test-secret-key", default_key_version="v1")
    cfg_v1 = _build_task_config(checker, expected_flag="CTF{flag}", key_version="v1")
    cfg_v2 = _build_task_config(checker, expected_flag="CTF{flag}", key_version="v2")

    prepared_v1 = checker.prepare_answer("CTF{flag}", cfg_v1)

    with pytest.raises(ValueError, match="HMAC key version mismatch"):
        checker.check(prepared_v1, cfg_v2)


@pytest.mark.asyncio
async def test_ctf_module_integration_with_fixture_config_reader() -> None:
    hmac_key = "dev-flag-hmac-secret-key-change-me"
    checker = ExactFlagChecker(hmac_key=hmac_key, default_key_version="v1")
    module = CtfModule(checker=checker)

    fixture = build_default_contract_fixture()
    reader = FixtureTaskConfigReader(fixture=fixture, hmac_key=hmac_key, key_version="v1")

    cfg_t1 = await reader.get_config("T1", 1)
    prepared_ok = module.prepare_answer("  CTF{reverse_alpha_1}\n", cfg_t1)
    prepared_bad = module.prepare_answer("CTF{wrong_flag}", cfg_t1)

    assert module.check(prepared_ok, cfg_t1) is True
    assert module.check(prepared_bad, cfg_t1) is False