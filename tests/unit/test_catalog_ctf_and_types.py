"""CTF, паролі, імена файлів і JSON каталогу проти contracts/types.schema.json."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError

from competition_engine.catalog.auth import hash_password, verify_password
from competition_engine.catalog.files import clean_file_name
from competition_engine.contracts import models as intake
from competition_engine.contracts import types as T
from competition_engine.modules.ctf.checker import ExactFlagChecker, normalize_flag
from competition_engine.modules.ctf.module import DEFAULT_SCORING, CtfModule
from competition_engine.modules.numeric.module import NumericModule

ROOT = Path(__file__).resolve().parents[2]
DATA = json.loads((ROOT / 'examples/Competition_Contract_Examples.json').read_text(encoding='utf-8'))
SCHEMA = json.loads((ROOT / 'contracts/types.schema.json').read_text(encoding='utf-8'))
AT = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)


def valid(name: str, payload) -> bool:
    return Draft202012Validator({'$defs': SCHEMA['$defs'], '$ref': '#/$defs/' + name},
                                format_checker=FormatChecker()).is_valid(payload)


@pytest.fixture
def module():
    return CtfModule(ExactFlagChecker({'k1': b'test-key'}, 'k1'))


def config(module, task_id, answer):
    return module.build_task_config(task_id, 1, 'exact_flag_v1', '1', T.CheckerInput(expected_answer=answer),
                                    DEFAULT_SCORING)


def test_normalization_strips_edges_keeps_case_and_inner_text():
    assert normalize_flag('  flag-A\r\n') == 'flag-A'
    assert normalize_flag('flag - A') == 'flag - A'
    with pytest.raises(ValueError):
        normalize_flag(' \n\t')


def test_official_submit_cases_agree_with_fixture(module):
    tasks = {t['task_id']: config(module, t['task_id'], t['demo_answer']) for t in DATA['tasks']}
    facts = {f['submission_id']: f for f in DATA['checked_facts']}
    for case in DATA['submit_cases']:
        cfg = tasks[case['task_id']]
        prepared = module.prepare_answer(case['answer'], cfg)
        assert module.check(prepared, cfg) is facts[case['case_id']]['correct'], case['case_id']


def test_private_config_never_contains_raw_answer_and_matches_schema(module):
    cfg = config(module, 'A', 'flag-A')
    payload = cfg.model_dump(mode='json')
    assert 'flag-A' not in json.dumps(payload) and valid('CtfTaskConfig', payload)
    assert module.check(module.prepare_answer('FLAG-A', cfg), cfg) is False
    other_key = CtfModule(ExactFlagChecker({'k1': b'other'}, 'k1'))
    assert other_key.check(other_key.prepare_answer('flag-A', cfg), cfg) is False


def test_module_rejects_foreign_checker_settings(module):
    with pytest.raises(ValueError):
        module.build_task_config('A', 1, 'numeric_v1', '1', T.CheckerInput(expected_answer='1'), DEFAULT_SCORING)
    with pytest.raises(ValueError):
        module.build_task_config('A', 1, 'exact_flag_v1', '1',
                                 T.CheckerInput(expected_answer='x', absolute_tolerance='0.1'), DEFAULT_SCORING)
    with pytest.raises(RuntimeError):
        ExactFlagChecker({}, None).reference_digest('flag')


def test_catalog_pins_key_and_intake_verifies_the_same_wire_digest():
    # RFC 4231, приклад 1: зовнішній еталон, а не відбиток від самого checker.
    key = b'\x0b' * 20
    digest = 'b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7'
    writer = CtfModule(ExactFlagChecker(keys={'old': key}, current_key_version='old'))
    cfg = config(writer, 'A', ' \tHi There\r\n')
    assert writer.version == cfg.module_version == cfg.checker_version == '1'
    assert (cfg.key_version, cfg.reference_digest) == ('old', digest)

    rotated = CtfModule(ExactFlagChecker(keys={'new': b'new-key', 'old': key}, current_key_version='new'))
    prepared = rotated.prepare_answer('Hi There', cfg)
    assert isinstance(prepared, T.PreparedCtfAnswer)
    assert prepared.digest == digest and rotated.check(prepared, cfg)
    assert config(rotated, 'B', 'Hi There').key_version == 'new'
    assert not rotated.check(prepared.model_copy(update={'key_version': 'new'}), cfg)
    with pytest.raises(RuntimeError, match='FLAG_HMAC_KEY'):
        CtfModule(ExactFlagChecker({'new': b'new-key'})).prepare_answer('Hi There', cfg)

    reader = CtfModule(ExactFlagChecker(hmac_key=key.decode('ascii'), default_key_version='old'))
    for version in ('1', '1.0.0'):
        wire = cfg.model_dump(mode='json') | {'checker_version': version, 'module_version': version}
        intake_cfg = intake.CtfTaskConfig.model_validate(wire)
        answer = reader.prepare_answer('\nHi There ', intake_cfg)
        assert isinstance(answer, intake.PreparedCtfAnswer)
        assert (answer.checker_version, answer.key_version, answer.digest) == (version, 'old', digest)
        assert reader.check(answer, intake_cfg)


def test_private_numeric_payloads_conform_to_official_discriminated_unions():
    module = NumericModule()
    config = module.build_task_config('TN', 1, 'numeric_v1', '1', T.CheckerInput(expected_answer='1.50'),
                                      DEFAULT_SCORING)
    answer = module.prepare_answer('1.5e0', config)
    assert type(config) is T.NumericTaskConfig and type(answer) is T.PreparedNumericAnswer
    assert valid('NumericTaskConfig', config.model_dump()) and valid('StoredTaskConfig', config.model_dump())
    assert valid('PreparedNumericAnswer', answer.model_dump()) and valid('PreparedAnswer', answer.model_dump())


def test_catalog_env_requires_its_own_key(monkeypatch):
    monkeypatch.delenv('FLAG_HMAC_KEY', raising=False)
    monkeypatch.delenv('FLAG_HMAC_KEY_VERSION', raising=False)
    with pytest.raises(RuntimeError, match='FLAG_HMAC_KEY'):
        config(CtfModule(), 'A', 'flag-A')
    monkeypatch.setenv('FLAG_HMAC_KEY', 'catalog-key')
    assert config(CtfModule(), 'A', 'flag-A').key_version == '1'
    monkeypatch.setenv('FLAG_HMAC_KEY_VERSION', 'rotated')
    assert config(CtfModule(), 'A', 'flag-A').key_version == 'rotated'


def test_module_uses_real_scoring_policy(module):
    assert module.score(1, False, DEFAULT_SCORING) == 0
    with pytest.raises(ValueError):
        module.score(-1, False, DEFAULT_SCORING)


def test_password_hash_round_trip():
    encoded = hash_password('correct horse')
    assert verify_password('correct horse', encoded) and not verify_password('wrong', encoded)
    assert not verify_password('x', 'garbage') and hash_password('a') != hash_password('a')


@pytest.mark.parametrize('raw, cleaned', [('../../etc/passwd', 'passwd'), ('C:\\temp\\dump.pcap', 'dump.pcap'),
                                          ('.hidden', 'hidden'), ('', 'attachment.bin'), ('a\x00b.txt', 'ab.txt'),
                                          ('звіт.zip', 'звіт.zip')])
def test_clean_file_name(raw, cleaned):
    assert clean_file_name(raw) == cleaned


def test_catalog_models_emit_schema_valid_json():
    card = T.TaskCard(event_id='E1', task_id='B', title='B', unlock_rule='after_solve', prerequisite_task_id='A',
                      access_status='locked', unique_solves=0, ordinary_value=0)
    samples = {
        'EventView': T.EventView(event_id='E1', title='T', description='', start_at=AT, end_at=AT, timezone='UTC',
                                 mode='team', state='live', module_key='ctf', config_version=1, module_version='1'),
        'TaskCard': card,
        'TaskDetail': T.TaskDetail(card=card, is_solved=False),
        'EntryRegistration': T.EntryRegistration(entry=T.EntryView(entry_id='G', event_id='E1', kind='team',
                                                                   display_name='Синя'), invite_code='abc'),
        'AttachmentLink': T.AttachmentLink(download_url='http://127.0.0.1:1/x?sig=1', expires_at=AT),
        'ModuleView': T.ModuleView(module_key='ctf', version='1', checker_types=['exact_flag_v1'],
                                   config_schema=CtfModule.config_schema),
        'ErrorResponse': T.ErrorResponse(reason_code='task_locked', message='m', request_id='r'),
    }
    for name, model in samples.items():
        payload = model.model_dump(mode='json', exclude_none=True)
        assert valid(name, payload), name
    assert samples['EventView'].model_dump(mode='json')['start_at'].endswith('Z')


def test_task_write_unlock_fields_match_schema_conditions():
    base = dict(track_id='t', title='x', statement='', checker_type='exact_flag_v1', checker_version='1',
                checker_config={'expected_answer': 'f'}, scoring_config=DEFAULT_SCORING.model_dump())
    good = [dict(unlock_rule='at_start'), dict(unlock_rule='at_time', opens_at='2026-12-01T20:00:00Z'),
            dict(unlock_rule='after_solve', prerequisite_task_id='A')]
    bad = [dict(unlock_rule='at_time'), dict(unlock_rule='after_solve'),
           dict(unlock_rule='at_start', prerequisite_task_id='A'),
           dict(unlock_rule='after_solve', prerequisite_task_id='A', opens_at='2026-12-01T20:00:00Z')]
    for extra in good:
        T.TaskWrite.model_validate(base | extra)
        assert valid('TaskWrite', base | extra)
    for extra in bad:
        with pytest.raises(ValidationError):
            T.TaskWrite.model_validate(base | extra)
        assert not valid('TaskWrite', base | extra)


def test_locked_detail_cannot_carry_statement_and_edits_need_a_field():
    card = T.TaskCard(event_id='E', task_id='T', title='T', unlock_rule='at_start', access_status='locked',
                      unique_solves=0, ordinary_value=0)
    with pytest.raises(ValidationError):
        T.TaskDetail(card=card, statement='secret', is_solved=False)
    for model in (T.EventEdit, T.TaskTextEdit):
        with pytest.raises(ValidationError):
            model.model_validate({})
    with pytest.raises(ValidationError):
        T.EventEdit.model_validate({'title': None})
    with pytest.raises(ValidationError):
        T.EntryRequest.model_validate({'action': 'join_team'})
    with pytest.raises(ValidationError):
        T.EventCreate.model_validate({'title': 't', 'description': '', 'timezone': 'UTC', 'mode': 'team',
                                      'module_key': 'ctf', 'start_at': '2026-12-01 18:00', 'end_at': AT})
