import pytest
from pydantic import ValidationError

from competition_engine.contracts.types import ScoringConfig
from competition_engine.modules.ctf.scoring import CtfScoringPolicy


@pytest.mark.parametrize(('count', 'first', 'ordinary'), [
    (0, 0, 0), (1, 120, 0), (2, 120, 100), (3, 120, 99), (4, 120, 98),
    (5, 120, 97), (100, 120, 2), (101, 120, 1), (102, 120, 1), (100_000, 120, 1),
])
def test_t06_demo_scores(count, first, ordinary):
    config = ScoringConfig(first_points=120, base_points=100, decay=1, floor=1)
    policy = CtfScoringPolicy()
    assert policy.score(count, True, config) == first
    assert policy.score(count, False, config) == ordinary


def test_policy_uses_all_published_parameters():
    config = ScoringConfig(first_points=53, base_points=23, decay=7, floor=10)
    policy = CtfScoringPolicy()
    assert policy.score(3, True, config) == 53
    assert [policy.score(n, False, config) for n in range(2, 6)] == [23, 16, 10, 10]
    with pytest.raises(ValueError):
        policy.score(-1, True, config)


@pytest.mark.parametrize('change', [
    {'first_points': 99}, {'floor': 101}, {'floor': -1}, {'decay': -1}, {'decay': True},
])
def test_invalid_policy_is_not_published(change):
    values = dict(first_points=120, base_points=100, decay=1, floor=1)
    with pytest.raises(ValidationError):
        ScoringConfig.model_validate(values | change)
