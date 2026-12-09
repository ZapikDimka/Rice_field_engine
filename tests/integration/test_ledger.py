"""Стик модулів 2 → 3 → 1 у справжньому PostgreSQL; жодних замін заліку."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Queue
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from competition_engine.catalog.modules import ModuleRegistry
from competition_engine.contracts.ports import CheckedFactSink, ProgressPort
from competition_engine.contracts.transaction import Transaction
from competition_engine.contracts.types import ApplyResult, CheckedSubmission, SolvedTaskSet
from competition_engine.scoring.db import connect
from competition_engine.modules.numeric.module import NumericModule
from competition_engine.scoring.ledger import ScoreLedger
from competition_engine.scoring.publisher import LeaderboardPublisher
from competition_engine.scoring.query import LeaderboardReader

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = json.loads((ROOT / 'examples/Competition_Contract_Examples.json').read_text(encoding='utf-8'))
BASE_TIME = datetime(2026, 12, 1, 18, 1, tzinfo=timezone.utc)


def worker_apply(sink: CheckedFactSink, fact: CheckedSubmission, tx: Transaction) -> ApplyResult:
    """Код учасника 2 імпортує лише порт і DTO: передає свою транзакцію, сам пише статус."""
    result = sink.apply_checked(fact, tx)
    status = ('correct' if result.new_solve else 'already_solved') if fact.correct else 'incorrect'
    tx.execute('''UPDATE submissions SET status=%s, correct=%s, checked_at=now()
                  WHERE submission_id=%s AND status='pending' ''', (status, fact.correct, fact.submission_id))
    return result


def catalog_progress(reader: ProgressPort, event_id: str, entry_id: str) -> SolvedTaskSet:
    """Код учасника 1 імпортує ProgressPort; не читає кеш чи реалізацію заліку."""
    return reader.get_solved_tasks(event_id, entry_id)


@dataclass(frozen=True)
class Profile:
    prefix: str
    event_id: str
    task_id: str

    def id(self, label):
        return self.prefix + label

    def fact(self, submission, entry, *, at=BASE_TIME, ingress='A', correct=True):
        return CheckedSubmission(event_id=self.event_id, task_id=self.task_id, entry_id=self.id(entry),
                                 submission_id=self.id(submission), received_at=at, ingress_id=ingress, correct=correct)

    def example_facts(self):
        # Лише ізолюємо непрозорі ID; поля та вхідний порядок — з офіційного файла.
        ids = ('event_id', 'task_id', 'entry_id', 'submission_id')
        return [CheckedSubmission.model_validate(f | {key: self.id(f[key]) for key in ids})
                for f in EXAMPLE['checked_facts']]

    def stage(self, facts, *, kind='team'):
        with connect() as tx, tx.cursor() as cur:
            cur.executemany('''INSERT INTO entries (event_id, entry_id, display_name, kind)
                               VALUES (%s,%s,%s,%s)''',
                            [(self.event_id, entry, entry.removeprefix(self.prefix), kind)
                             for entry in sorted({f.entry_id for f in facts})])
            cur.executemany('''INSERT INTO submissions (event_id, task_id, entry_id, submission_id, received_at, ingress_id)
                               VALUES (%s,%s,%s,%s,%s,%s)''',
                            [(f.event_id, f.task_id, f.entry_id, f.submission_id, f.received_at, f.ingress_id) for f in facts])

    def score_state(self):
        with connect() as tx:
            return tx.execute('''SELECT unique_solves, winner_entry_id, first_submission_id, ordinary_value, revision
                                 FROM task_scores WHERE task_id=%s''', (self.task_id,)).fetchone()


@pytest.fixture
def profile(request):
    prefix = f'ledger-{uuid4().hex}:'
    p = Profile(prefix, prefix + EXAMPLE['event']['event_id'], prefix + EXAMPLE['tasks'][0]['task_id'])
    with connect() as tx:
        tx.execute("INSERT INTO events (event_id, end_at) VALUES (%s, now() + interval '1 day')", (p.event_id,))
        tx.execute('INSERT INTO tasks (event_id, task_id, scoring_config) VALUES (%s,%s,%s)',
                   (p.event_id, p.task_id, Jsonb(getattr(request, 'param', EXAMPLE['scoring']))))
    yield p
    # Кожен тест прибирає лише власну подію навіть при паралельному запуску.
    with connect() as tx:
        tx.execute('''DELETE FROM leaderboard_snapshot_rows WHERE snapshot_id IN
                      (SELECT snapshot_id FROM leaderboard_snapshots WHERE event_id=%s)''', (p.event_id,))
        tx.execute('DELETE FROM leaderboard_snapshots WHERE event_id=%s', (p.event_id,))
        tx.execute('DELETE FROM task_scores WHERE event_id=%s', (p.event_id,))
        tx.execute('DELETE FROM solves WHERE event_id=%s', (p.event_id,))
        tx.execute('DELETE FROM submissions WHERE event_id=%s', (p.event_id,))
        tx.execute('DELETE FROM tasks WHERE event_id=%s', (p.event_id,))
        tx.execute('DELETE FROM entries WHERE event_id=%s', (p.event_id,))
        tx.execute('DELETE FROM events WHERE event_id=%s', (p.event_id,))


def snapshot_rows(reader, event_id, version):
    first = reader.get_page(event_id, page=1, version=version)
    rows = list(first.rows)
    for page in range(2, (first.total_entries + first.page_size - 1) // first.page_size + 1):
        rows.extend(reader.get_page(event_id, page=page, version=version).rows)
    assert len(rows) == first.total_entries
    return rows


def test_canonical_after_every_fact(profile):
    ledger, publisher, reader = ScoreLedger(), LeaderboardPublisher(), LeaderboardReader()
    facts = profile.example_facts()
    profile.stage(facts)
    transitions = [(True, True, 1), (True, True, 2), (False, False, 2), (False, False, 2), (True, False, 3)]
    for fact, expected, transition in zip(facts, EXAMPLE['expected_after_each_fact'], transitions, strict=True):
        assert fact.submission_id == profile.id(expected['after'])
        with connect() as tx:
            result = worker_apply(ledger, fact, tx)
        assert (result.new_solve, result.winner_changed, result.unique_solves) == transition
        assert profile.score_state()[1] == profile.id(expected['first'])
        snap = publisher.publish_snapshot(profile.event_id, final=False)
        rows = snapshot_rows(reader, profile.event_id, snap.version)
        points = {r.entry_id.removeprefix(profile.prefix): r.points for r in rows if r.solves}
        assert points == expected['points']
        assert all(r.points == r.firsts == 0 for r in rows if not r.solves)
        assert [r.entry_id for r in rows if r.firsts] == [profile.id(expected['first'])]

    final = EXAMPLE['expected_final']
    assert profile.score_state()[0] == final['unique_solves']
    assert sum(r.points for r in rows) == final['total_points']
    assert {r.entry_id.removeprefix(profile.prefix): r.rank for r in rows} == final['rank']
    with connect() as tx:
        statuses = dict(tx.execute('SELECT submission_id, status FROM submissions WHERE event_id=%s', (profile.event_id,)))
        assert [statuses[f.submission_id] for f in facts] == ['correct', 'correct', 'already_solved', 'incorrect', 'correct']


def test_ledger_calls_the_pinned_numeric_module(profile, monkeypatch):
    module = NumericModule()
    calls = []
    score = module.score

    def record(unique_solves, is_first, scoring_config):
        calls.append((unique_solves, is_first))
        return score(unique_solves, is_first, scoring_config)

    monkeypatch.setattr(module, 'score', record)
    ledger = ScoreLedger(ModuleRegistry([module]))
    facts = [profile.fact(f'S{i}', f'G{i}') for i in range(2)]
    profile.stage(facts)
    with connect() as tx:
        tx.execute("UPDATE events SET module_key='numeric', module_version='1' WHERE event_id=%s", (profile.event_id,))
        for fact in facts:
            assert worker_apply(ledger, fact, tx).new_solve
    assert calls == [(1, False), (2, False)]
    assert profile.score_state()[3] == 100


@pytest.mark.parametrize('order', [(4, 3, 2, 1, 0), (2, 0, 4, 3, 1)])
def test_other_delivery_orders_and_repeats(profile, order):
    facts = profile.example_facts()
    profile.stage(facts)
    ledger = ScoreLedger()
    for pos in order:
        with connect() as tx:
            worker_apply(ledger, facts[pos], tx)
    stable = profile.score_state()
    assert stable[:4] == (3, profile.id('G1'), profile.id('S1'), 99)
    with connect() as tx:
        for fact in facts:
            result = worker_apply(ledger, fact, tx)
            assert result == ApplyResult(new_solve=False, winner_changed=False, unique_solves=3)
        solves = dict(tx.execute('SELECT entry_id, earliest_correct_submission_id FROM solves WHERE event_id=%s',
                                 (profile.event_id,)))
    assert solves == {profile.id(f'G{i}'): profile.id(s) for i, s in enumerate(['S1', 'S2', 'S5'], start=1)}
    assert profile.score_state() == stable
    snap = LeaderboardPublisher().publish_snapshot(profile.event_id, final=False)
    rows = snapshot_rows(LeaderboardReader(), profile.event_id, snap.version)
    assert {r.entry_id.removeprefix(profile.prefix): r.points for r in rows} == EXAMPLE['expected_after_each_fact'][-1]['points']
    assert {r.entry_id.removeprefix(profile.prefix): r.rank for r in rows} == EXAMPLE['expected_final']['rank']


def test_t05_late_facts_change_existing_solves_and_both_binary_tiebreakers(profile):
    ledger = ScoreLedger()
    wrong = profile.fact('first-but-wrong', 'G3', at=BASE_TIME - timedelta(seconds=2), correct=False)
    late = profile.fact('late', 'G2', at=BASE_TIME + timedelta(seconds=1))
    first_a = profile.fact('S1', 'G1', ingress='ä')
    better_ingress = profile.fact('S-ж', 'G2', ingress='z')
    better_submission = profile.fact('S-z', 'G1', ingress='z')
    same_winner = profile.fact('S-Z', 'G1', ingress='z')
    facts = [wrong, late, first_a, better_ingress, better_submission, same_winner]
    profile.stage(facts)
    transitions = [(False, False, 0), (True, True, 1), (True, True, 2), (False, True, 2), (False, True, 2), (False, False, 2)]
    for fact, expected in zip(facts, transitions, strict=True):
        with connect() as tx:
            result = worker_apply(ledger, fact, tx)
        assert (result.new_solve, result.winner_changed, result.unique_solves) == expected
        if fact.correct:
            assert profile.score_state()[1:3] == (fact.entry_id, fact.submission_id)
        else:
            assert profile.score_state() is None

    with connect() as tx:
        recorded = tx.execute('''SELECT submission_id FROM submissions WHERE event_id=%s AND correct
                                 ORDER BY received_at, ingress_id COLLATE "C", submission_id COLLATE "C"''', (profile.event_id,))
        ordered = sorted((f for f in facts if f.correct), key=lambda f: (f.received_at, f.ingress_id, f.submission_id))
        assert [row[0] for row in recorded] == [f.submission_id for f in ordered]
    assert profile.score_state()[2] == ordered[0].submission_id


@pytest.mark.parametrize(('kind', 'second_entry', 'count'), [('team', 'G1', 1), ('individual', 'G2', 2)])
def test_t03_racing_first_insert_on_independent_connections(profile, kind, second_entry, count):
    ledger = ScoreLedger()
    later = profile.fact('S2', 'G1', at=BASE_TIME + timedelta(seconds=1), ingress='B')
    earlier = profile.fact('S1', second_entry, ingress='A')
    profile.stage([later, earlier], kind=kind)
    backend = Queue()

    def contender():
        with connect() as other:
            other.execute("SET LOCAL lock_timeout='8s'")
            backend.put(other.info.backend_pid)
            return worker_apply(ledger, earlier, other)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with connect() as tx:
            assert worker_apply(ledger, later, tx).new_solve
            future = pool.submit(contender)
            other_pid = backend.get(timeout=5)
            assert other_pid != tx.info.backend_pid
            # Не покладаємось на випадковий порядок потоків: СУБД підтверджує,
            # що друга перша вставка вже чекає на НЕЗАФІКСОВАНИЙ рядок першої.
            deadline = time.monotonic() + 5
            while not tx.execute('SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))', (other_pid,)).fetchone()[0]:
                if time.monotonic() >= deadline:
                    pytest.fail('Не вдалося відтворити очікування на першу вставку')
                time.sleep(0.01)
        result = future.result(timeout=8)
    assert result == ApplyResult(new_solve=(kind == 'individual'), winner_changed=(kind == 'individual'), unique_solves=count)
    assert profile.score_state()[:3] == (count, earlier.entry_id, earlier.submission_id)
    with connect() as tx:
        assert tx.execute('SELECT count(*) FROM solves WHERE task_id=%s', (profile.task_id,)).fetchone()[0] == count
    # Для учасників команди каталог передає той самий entry_id. В особистому
    # режимі різні entry_id мають окремий прогрес навіть за однакового завдання.
    for fact in [earlier, later]:
        assert catalog_progress(ledger, profile.event_id, fact.entry_id).solved_tasks == [profile.task_id]


def test_caller_rollback_between_ledger_and_submission_then_retry(profile):
    ledger = ScoreLedger()
    fact = profile.fact('S', 'G')
    profile.stage([fact])

    class WorkerInterrupted(Exception):
        pass

    with pytest.raises(WorkerInterrupted):
        with connect() as tx:
            assert ledger.apply_checked(fact, tx).new_solve
            assert tx.execute('SELECT 1 FROM solves WHERE task_id=%s', (profile.task_id,)).fetchone() == (1,)
            assert catalog_progress(ledger, fact.event_id, fact.entry_id).solved_tasks == []
            raise WorkerInterrupted  # Після змін заліку, до фіксації статусу worker.
    assert profile.score_state() is None
    assert catalog_progress(ledger, fact.event_id, fact.entry_id).solved_tasks == []
    with connect() as tx:
        assert tx.execute('SELECT status, correct FROM submissions WHERE submission_id=%s', (fact.submission_id,)).fetchone() == ('pending', None)
        assert worker_apply(ledger, fact, tx) == ApplyResult(new_solve=True, winner_changed=True, unique_solves=1)
    assert catalog_progress(ledger, fact.event_id, fact.entry_id).solved_tasks == [fact.task_id]
    assert catalog_progress(ledger, profile.id('another-event'), fact.entry_id).solved_tasks == []
    with connect() as tx:
        assert worker_apply(ledger, fact, tx) == ApplyResult(new_solve=False, winner_changed=False, unique_solves=1)
        assert tx.execute('SELECT count(*) FROM leaderboard_snapshots WHERE event_id=%s', (fact.event_id,)).fetchone() == (0,)


def test_t06_five_entries_floor_and_team_repeat(profile):
    ledger = ScoreLedger()
    facts = [profile.fact(f'S{i}', f'G{i}', at=BASE_TIME + timedelta(seconds=i)) for i in range(1, 103)]
    repeat = profile.fact('repeat', 'G2', at=BASE_TIME + timedelta(minutes=3))
    profile.stage([*facts, repeat])
    checkpoints = {1: (0, 120), 2: (100, 220), 3: (99, 318), 4: (98, 414), 5: (97, 508),
                   100: (2, 318), 101: (1, 220), 102: (1, 221)}
    with connect() as tx:
        for n, fact in enumerate(facts, start=1):
            result = worker_apply(ledger, fact, tx)
            assert result == ApplyResult(new_solve=True, winner_changed=(n == 1), unique_solves=n)
            if n in checkpoints:
                row = tx.execute('''SELECT ts.ordinary_value, sum(CASE WHEN s.entry_id=ts.winner_entry_id
                                    THEN (t.scoring_config->>'first_points')::bigint ELSE ts.ordinary_value END)
                                    FROM task_scores ts JOIN tasks t USING (task_id) JOIN solves s USING (task_id)
                                    WHERE ts.task_id=%s GROUP BY ts.ordinary_value''', (profile.task_id,)).fetchone()
                assert row == checkpoints[n]
        assert worker_apply(ledger, repeat, tx) == ApplyResult(new_solve=False, winner_changed=False, unique_solves=102)
    assert profile.score_state() == (102, facts[0].entry_id, facts[0].submission_id, 1, 102)


@pytest.mark.parametrize('profile', [dict(first_points=53, base_points=23, decay=7, floor=10)], indirect=True)
def test_ledger_and_snapshot_use_published_task_configuration(profile):
    ledger = ScoreLedger()
    facts = [profile.fact(f'S{i}', f'G{i}') for i in range(4)]
    profile.stage(facts)
    with connect() as tx:
        for fact in facts:
            worker_apply(ledger, fact, tx)
    assert profile.score_state()[3] == 10
    snap = LeaderboardPublisher().publish_snapshot(profile.event_id, final=False)
    rows = snapshot_rows(LeaderboardReader(), profile.event_id, snap.version)
    assert [(r.entry_id, r.points) for r in rows] == [(f.entry_id, 53 if i == 0 else 10) for i, f in enumerate(facts)]
