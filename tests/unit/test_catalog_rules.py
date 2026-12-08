"""Каталог без БД: правила відкриття, часові пояси, цикли, стан події (T02, T04 на рівні правил)."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from competition_engine.catalog.rules import EventWindow, UnlockSpec, effective_state, find_cycle, task_access
from competition_engine.catalog.zones import local_to_utc, require_zone
from competition_engine.contracts.enums import ReasonCode as IntakeReasonCode
from competition_engine.contracts.errors import HTTP_STATUS, CompetitionError, DomainError
from competition_engine.contracts.types import AccessStatus, EventState, ReasonCode, UnlockRule

ROOT = Path(__file__).resolve().parents[2]
DATA = json.loads((ROOT / 'examples/Competition_Contract_Examples.json').read_text(encoding='utf-8'))
UTC = timezone.utc


def ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


EVENT = EventWindow(ts(DATA['event']['start_at']), ts(DATA['event']['end_at']), published=True)
TASKS = [UnlockSpec(t['task_id'], UnlockRule(t['unlock']), ts(t['opens_at']) if 'opens_at' in t else None,
                    t.get('prerequisite')) for t in DATA['tasks']]


def open_tasks(solved, at, event=EVENT):
    return [t.task_id for t in TASKS if task_access(t, event, solved, at) == AccessStatus.OPEN]


@pytest.mark.parametrize('case', DATA['catalog_cases'], ids=lambda c: f"{c['user_id']}@{c['at']}")
def test_official_catalog_cases(case):
    assert open_tasks(case['solved_tasks'], ts(case['at'])) == case['open_tasks']


def test_window_boundaries_are_start_inclusive_and_opens_at_inclusive():
    start = EVENT.start_at
    assert open_tasks([], start - timedelta(milliseconds=1)) == []
    assert open_tasks([], start) == ['A']
    opens_c = TASKS[2].opens_at
    assert 'C' not in open_tasks([], opens_c - timedelta(microseconds=1))
    assert 'C' in open_tasks([], opens_c)
    # Після фінішу умову видно; нові спроби/посилання забороняє перевірка end_at окремо.
    assert open_tasks(['A'], EVENT.end_at + timedelta(days=1)) == ['A', 'B', 'C']


def test_unpublished_event_opens_nothing_and_prerequisite_needs_solve():
    draft = EventWindow(EVENT.start_at, EVENT.end_at, published=False)
    assert open_tasks(['A'], EVENT.start_at + timedelta(hours=3), draft) == []
    assert 'B' not in open_tasks([], EVENT.start_at + timedelta(hours=3))
    assert 'B' in open_tasks(['A'], EVENT.start_at + timedelta(hours=3))


def test_effective_state_follows_clock_but_keeps_explicit_states():
    s, e = EVENT.start_at, EVENT.end_at
    assert effective_state(EventState.SCHEDULED, s, e, s - timedelta(seconds=1)) == EventState.SCHEDULED
    assert effective_state(EventState.SCHEDULED, s, e, s) == EventState.LIVE
    assert effective_state(EventState.LIVE, s, e, e) == EventState.FINALIZING
    for kept in (EventState.DRAFT, EventState.FINALIZING, EventState.FINISHED):
        assert effective_state(kept, s, e, s) == kept


@pytest.mark.parametrize('graph, cycle', [
    ({'A': None, 'B': 'A', 'C': None}, None),
    ({'A': 'B', 'B': 'A'}, ['A', 'B', 'A']),
    ({'A': None, 'B': 'C', 'C': 'D', 'D': 'B'}, ['B', 'C', 'D', 'B']),
    ({'X': 'Y', 'Y': 'Z', 'Z': None, 'W': 'X'}, None),
    ({'A': 'missing'}, None),
])
def test_find_cycle(graph, cycle):
    assert find_cycle(graph) == cycle


@pytest.mark.parametrize('zone, local', [
    ('Europe/Kyiv', datetime(2026, 12, 1, 20, 0)),
    ('America/New_York', datetime(2026, 12, 1, 13, 0)),
    ('Asia/Tokyo', datetime(2026, 12, 2, 3, 0)),
    ('UTC', datetime(2026, 12, 1, 18, 0)),
])
def test_one_global_start_in_three_zones(zone, local):
    """ТЗ §4: 18:00 UTC = 20:00 Київ = 13:00 Нью-Йорк = 03:00 наступного дня в Токіо."""
    assert local_to_utc(local, zone) == datetime(2026, 12, 1, 18, 0, tzinfo=UTC)


def test_dst_overlap_requires_an_explicit_occurrence():
    with pytest.raises(DomainError) as overlap:
        local_to_utc(datetime(2026, 10, 25, 3, 30), 'Europe/Kyiv')
    assert 'двічі' in overlap.value.message and '00:30 UTC' in overlap.value.message
    repeated = datetime(2026, 10, 25, 3, 30)
    assert local_to_utc(repeated, 'Europe/Kyiv', 0) == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert local_to_utc(repeated, 'Europe/Kyiv', 1) == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
    assert local_to_utc(datetime(2026, 10, 25, 5, 0), 'Europe/Kyiv') == datetime(2026, 10, 25, 3, 0, tzinfo=UTC)


@pytest.mark.parametrize('fold', [None, 0, 1])
def test_dst_gap_has_no_valid_occurrence(fold):
    with pytest.raises(DomainError) as gap:
        local_to_utc(datetime(2026, 3, 29, 3, 30), 'Europe/Kyiv', fold)
    assert gap.value.reason_code == ReasonCode.INVALID_INPUT and 'не існує' in gap.value.message


def test_unknown_zone_is_invalid_input():
    require_zone('Europe/Kyiv')
    for bad in ('Mars/Olympus', '../etc/passwd', ''):
        with pytest.raises(DomainError):
            require_zone(bad)


def test_every_reason_code_has_http_status():
    assert set(HTTP_STATUS) == set(ReasonCode) == set(IntakeReasonCode)
    for code in ReasonCode:
        intake_code = IntakeReasonCode(code.value)
        catalog_error = DomainError(code, 'x')
        intake_error = CompetitionError(intake_code, 'x')
        assert catalog_error.reason_code is code
        assert intake_error.reason_code is intake_code
        assert catalog_error.status == intake_error.status_code == HTTP_STATUS[code]
    assert DomainError(ReasonCode.TASK_LOCKED, 'x').status == 409
    assert DomainError(ReasonCode.QUOTA_EXCEEDED, 'x').status == 413
