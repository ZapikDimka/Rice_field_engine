"""Числовий модуль: канонічний приватний формат, безпечні межі та точний включний допуск."""
from decimal import Inexact, localcontext

import pytest

from competition_engine.contracts import models as intake
from competition_engine.contracts import types as catalog
from competition_engine.contracts.modules import CompetitionModule
from competition_engine.modules.ctf.module import DEFAULT_SCORING
from competition_engine.modules.numeric.module import NumericModule

MODULE = NumericModule()


def config(expected='0', **options):
    return MODULE.build_task_config('TN', 4, 'numeric_v1', '1', catalog.CheckerInput(expected_answer=expected,
                                                                                    **options), DEFAULT_SCORING)


def test_contract_versions_schema_and_shared_scoring():
    assert isinstance(MODULE, CompetitionModule)
    assert (MODULE.module_key, MODULE.version, MODULE.checker_types, MODULE.checker_version) == (
        'numeric', '1', ['numeric_v1'], '1')
    schema = MODULE.config_schema
    assert schema['required'] == ['expected_answer'] and schema['properties']['expected_answer']['writeOnly']
    assert schema['properties']['absolute_tolerance']['default'] == '0'
    assert MODULE.score(5, True, DEFAULT_SCORING) == 120 and MODULE.score(5, False, DEFAULT_SCORING) == 97


@pytest.mark.parametrize('text,canonical', [
    (' -000.000e+45 ', '0'), ('\t+.12E+2\n', '12'), ('-000.001200', '-0.0012'), ('0004.', '4'),
    ('1e-100', '0.' + '0' * 99 + '1'), ('9e99', '9' + '0' * 99),
])
def test_private_configuration_and_both_prepared_formats_are_canonical(text, canonical):
    stored = config(text)
    assert (stored.expected_value, stored.absolute_tolerance) == (canonical, '0')
    for task, answer_type in ((stored, catalog.PreparedNumericAnswer),
                              (intake.NumericTaskConfig.model_validate(stored.model_dump()), intake.PreparedNumericAnswer)):
        answer = MODULE.prepare_answer(text, task)
        assert type(answer) is answer_type
        assert answer.model_dump() == {'checker_type': 'numeric_v1', 'checker_version': '1', 'value': canonical}
        assert MODULE.check(answer, task)


@pytest.mark.parametrize('answer,accepted', [
    ('-2.510', True), ('-2.49', True), ('-2.491', True), ('-2.510000000000000000000000000001', False),
    ('-2.489999999999999999999999999999', False),
])
def test_inclusive_tolerance_on_both_sides(answer, accepted):
    task = config('-2.50', absolute_tolerance='1E-2')
    assert MODULE.check(MODULE.prepare_answer(answer, task), task) is accepted


def test_extreme_values_are_compared_without_rounding_or_float_overflow():
    maximum = '9' * 100 + '.' + '9' * 100
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.traps[Inexact] = True
        task = config(maximum, absolute_tolerance='1e-100')
        assert MODULE.check(MODULE.prepare_answer(maximum[:-1] + '8', task), task)
        assert not MODULE.check(MODULE.prepare_answer(maximum[:-1] + '7', task), task)
        assert not MODULE.check(MODULE.prepare_answer('-' + maximum, task), task)


@pytest.mark.parametrize('text', [
    '', ' ', '.', 'NaN', '-sNaN', '+Infinity', 'inf', '1,5', '0x1', '1_000', '١٢', '1 2',
    '1e+', '1e' + '9' * 240, '1e-101', '1e100', '9' * 101, '0.' + '0' * 100 + '1', '0' * 257,
])
def test_rejects_invalid_inputs_as_answers_references_and_tolerances(text):
    with pytest.raises(ValueError):
        MODULE.prepare_answer(text, config())
    with pytest.raises(ValueError):
        config(text)
    with pytest.raises(ValueError):
        config(absolute_tolerance=text)


def test_absent_tolerance_defaults_to_zero_but_null_and_negative_are_invalid():
    task = config('-.25')
    assert MODULE.check(MODULE.prepare_answer('-.2500', task), task)
    assert not MODULE.check(MODULE.prepare_answer('-.25000000000000000000000000001', task), task)
    assert config(absolute_tolerance='-0').absolute_tolerance == '0'
    for value in (None, '-1e-100'):
        with pytest.raises(ValueError):
            config(absolute_tolerance=value)


def test_refuses_unregistered_checker_versions_and_foreign_prepared_answers():
    task = config()
    for checker, version in (('numeric_v1', '2'), ('exact_flag_v1', '1')):
        with pytest.raises(ValueError):
            MODULE.build_task_config('TN', 4, checker, version, catalog.CheckerInput(expected_answer='0'), DEFAULT_SCORING)
    with pytest.raises(ValueError):
        MODULE.prepare_answer('1', task.model_copy(update={'checker_version': '2'}))
    with pytest.raises(ValueError):
        MODULE.check(intake.PreparedNumericAnswer(checker_version='2', value='0'), task)
    with pytest.raises(ValueError):
        MODULE.check(intake.PreparedCtfAnswer(checker_version='1', key_version='1', digest='123'), task)


@pytest.mark.parametrize('field,bad', [('expected_value', '123456secret'), ('absolute_tolerance', '-123.456')])
def test_invalid_stored_config_is_rejected_before_receipt_without_echoing_private_values(field, bad):
    task = intake.NumericTaskConfig.model_validate(config().model_dump() | {field: bad})
    with pytest.raises(ValueError) as caught:
        MODULE.prepare_answer('0', task)
    assert bad not in str(caught.value)
