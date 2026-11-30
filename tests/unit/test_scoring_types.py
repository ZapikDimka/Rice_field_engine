import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError

from competition_engine.contracts.types import CheckedSubmission, LeaderboardPage, SolvedTaskSet, TaskAccessContext

ROOT = Path(__file__).resolve().parents[2]


def test_boundary_models_emit_canonical_json():
    examples = json.loads((ROOT / 'examples/Boundary_Examples.json').read_text(encoding='utf-8'))
    cases = json.loads((ROOT / 'examples/Competition_Contract_Examples.json').read_text(encoding='utf-8'))
    schema = json.loads((ROOT / 'contracts/types.schema.json').read_text(encoding='utf-8'))
    samples = [(TaskAccessContext, examples['context']), (SolvedTaskSet, examples['progress']),
               (LeaderboardPage, examples['leaderboard'])]
    samples.extend((CheckedSubmission, fact) for fact in cases['checked_facts'])
    for model, sample in samples:
        obj = model.model_validate(sample)
        payload = obj.model_dump(mode='json')
        definition = schema['$defs'][model.__name__]
        Draft202012Validator({'$defs': schema['$defs'], **definition}, format_checker=FormatChecker()).validate(payload)
        assert model.model_validate(payload) == obj


def test_timestamp_accepts_aware_python_datetime_and_only_utc_wire_format():
    fact = dict(event_id='E', task_id='T', entry_id='G', submission_id='S', ingress_id='A', correct=True)
    local_time = datetime(2026, 12, 1, 20, tzinfo=timezone(timedelta(hours=2)))
    assert CheckedSubmission(**fact, received_at=local_time).model_dump(mode='json')['received_at'] == '2026-12-01T18:00:00Z'
    for invalid in (local_time.replace(tzinfo=None), local_time.isoformat(), 0):
        with pytest.raises(ValidationError):
            CheckedSubmission(**fact, received_at=invalid)
    with pytest.raises(ValidationError):
        CheckedSubmission(**fact, received_at=local_time, author_id='u1')
