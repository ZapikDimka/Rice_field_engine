"""Автономний PostgreSQL + Redis; потрібна попередня міграція --standalone."""
import json
import time
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event, current_thread, main_thread
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from competition_engine.contracts.types import CheckedSubmission
from competition_engine.scoring import db, snapshot_cache
from competition_engine.scoring.finalize import EventFinalizer
from competition_engine.scoring.ledger import ScoreLedger
from competition_engine.scoring.publisher import FinalizationBlocked, LeaderboardPublisher
from competition_engine.scoring.query import LeaderboardReader, SnapshotNotFound
from competition_engine.scoring.reconcile import reconcile

EXAMPLES = Path(__file__).resolve().parents[2] / 'examples' / 'Competition_Contract_Examples.json'


@pytest.fixture
def event(monkeypatch):
    monkeypatch.setenv('LEADERBOARD_PAGE_SIZE', '2')
    monkeypatch.setenv('LEADERBOARD_READ_MODE', 'redis')
    monkeypatch.delenv('EXPECTED_INGRESS_IDS', raising=False)
    event_id = f'test-{uuid4().hex}'
    with db.connect() as tx:
        assert tx.execute("SELECT 1 FROM scoring_migrations WHERE name='tests/profile/external.sql'").fetchone(), \
            'Ці тести потребують автономної, а не інтегрованої схеми'
        tx.execute("INSERT INTO events(event_id,end_at,state) VALUES (%s,now()+interval '1 day','scheduled')", (event_id,))
    try:
        yield event_id
    finally:
        with db.connect() as tx:
            for relation in ('leaderboard_snapshots', 'task_scores', 'solves', 'submissions',
                             'ingress_runs', 'tasks', 'entries', 'events'):
                tx.execute(f'DELETE FROM {relation} WHERE event_id=%s', (event_id,))
        redis = snapshot_cache.client()
        keys = list(redis.scan_iter(f'competition:leaderboard:{event_id}:*'))
        if keys:
            redis.delete(*keys)


def entries(tx, event, names):
    with tx.cursor() as cur:
        cur.executemany('INSERT INTO entries(entry_id,event_id,display_name) VALUES (%s,%s,%s)',
                        [(f'{event}:{name}', event, name) for name in names])


def task(tx, event, name, config):
    tx.execute('INSERT INTO tasks(task_id,event_id,scoring_config) VALUES (%s,%s,%s)',
               (f'{event}:{name}', event, Jsonb(config)))


def receive(tx, fact):
    tx.execute('''INSERT INTO submissions(submission_id,event_id,task_id,entry_id,received_at,ingress_id)
                  VALUES (%s,%s,%s,%s,%s,%s)''', (fact.submission_id, fact.event_id, fact.task_id,
                                                   fact.entry_id, fact.received_at, fact.ingress_id))


def check(tx, fact):
    result = ScoreLedger().apply_checked(fact, tx)
    status = ('correct' if result.new_solve else 'already_solved') if fact.correct else 'incorrect'
    tx.execute('UPDATE submissions SET status=%s,correct=%s,checked_at=now() WHERE submission_id=%s',
               (status, fact.correct, fact.submission_id))


def run(tx, event, node, suffix, status):
    tx.execute('''INSERT INTO ingress_runs(ingress_run_id,event_id,ingress_id,status,drained_at)
                  VALUES (%s,%s,%s,%s,CASE WHEN %s THEN now() END)''',
               (f'{event}:{suffix}', event, node, status, status == 'drained'))


def expire(tx, event):
    tx.execute("UPDATE events SET state='finalizing',end_at=now()-interval '1 second' WHERE event_id=%s", (event,))


def test_empty_states(event):
    reader = LeaderboardReader()
    with pytest.raises(SnapshotNotFound, match='ще немає'):
        reader.get_page(event)
    s = LeaderboardPublisher().publish_snapshot(event)
    with pytest.raises(SnapshotNotFound, match='версію'):
        reader.get_page(event, 1, version=s.version + 1)
    board = reader.get_page(event)
    assert (board.version, board.page, board.page_size, board.total_entries, board.rows) == (s.version, 1, 2, 0, [])
    assert reader.get_page(event, 2, s.version).rows == []
    assert snapshot_cache.client().get(snapshot_cache.latest_key(event)) == str(s.version)


def test_t07_ranking_and_pinned_pages(event, monkeypatch):
    monkeypatch.setenv('LEADERBOARD_PAGE_SIZE', '3')
    with db.connect() as tx:
        entries(tx, event, ['D', 'C', 'B', 'A', 'X', 'F'])
        for name, base in [('I', 1), ('II', 60), ('III', 60), ('IV', 120)]:
            task(tx, event, name, {'first_points': 120, 'base_points': base, 'decay': 0, 'floor': 1})
    publisher, reader = LeaderboardPublisher(), LeaderboardReader()
    with db.connect() as worker:
        for name, ordered in [('I', 'A'), ('II', 'XBC'), ('III', 'XBC'), ('IV', 'XD')]:
            for i, who in enumerate(ordered):
                fact = CheckedSubmission(event_id=event, task_id=f'{event}:{name}', entry_id=f'{event}:{who}',
                                         submission_id=f'{event}:{name}-{who}', ingress_id='A', correct=True,
                                         received_at=datetime(2026, 1, 1, 0, 0, i, tzinfo=timezone.utc))
                receive(worker, fact)
                check(worker, fact)
        # Жодної частини незакоміченої транзакції не видно іншому видавцю.
        before = publisher.publish_snapshot(event)
        assert all(row.points == 0 for page in (1, 2) for row in reader.get_page(event, page, before.version).rows)
    first = publisher.publish_snapshot(event)
    page1 = reader.get_page(event, 1, first.version)
    with db.connect() as tx:
        tx.execute("UPDATE entries SET display_name='Нова назва' WHERE entry_id=%s", (f'{event}:C',))
    # Інший процес стартував із новою конфігурацією розміру сторінки.
    monkeypatch.setenv('LEADERBOARD_PAGE_SIZE', '2')
    second = LeaderboardPublisher().publish_snapshot(event)
    snapshot_cache.client().delete(snapshot_cache.page_key(event, first.version, 2))
    page2 = reader.get_page(event, 2, first.version)
    assert page1.version == page2.version == first.version < second.version
    assert (page1.page_size, page2.page_size, page2.total_entries) == (3, 3, 6)
    assert [(r.display_name, r.points, r.firsts, r.solves, r.rank) for r in page1.rows + page2.rows] == [
        ('X', 360, 3, 3, 1), ('A', 120, 1, 1, 2), ('B', 120, 0, 2, 3),
        ('C', 120, 0, 2, 3), ('D', 120, 0, 1, 5), ('F', 0, 0, 0, 6)]
    assert reader.get_page(event, 2).rows[1].display_name == 'Нова назва'
    assert snapshot_cache.client().get(snapshot_cache.latest_key(event)) == str(second.version)


def test_t10_cache_loss_outage_and_recovery(event, monkeypatch):
    with db.connect() as tx:
        entries(tx, event, 'ABC')
    publisher, reader = LeaderboardPublisher(), LeaderboardReader()
    v1 = publisher.publish_snapshot(event).version
    redis = snapshot_cache.client()
    tip = snapshot_cache.latest_key(event)
    p1, p2 = (snapshot_cache.page_key(event, v1, n) for n in (1, 2))
    expected = reader.get_page(event, 2, v1)
    # Видаляємо ВИКЛЮЧНО ключі нашої події. Один виклик відновлює цілу версію.
    redis.delete(tip, p1, p2)
    assert reader.get_page(event, 2) == expected
    assert redis.mget(tip, p1, p2) == [str(v1), reader.get_page(event, 1, v1).model_dump_json(),
                                       expected.model_dump_json()]
    # Реальна мережева відмова: порт зарезервований тестом і не слухає TCP.
    with socket.socket() as sock, monkeypatch.context() as mp:
        sock.bind(('127.0.0.1', 0))
        offline = Redis(host='127.0.0.1', port=sock.getsockname()[1], socket_connect_timeout=0.1,
                        socket_timeout=0.1, decode_responses=True, retry=Retry(NoBackoff(), 0))
        mp.setattr(snapshot_cache, 'client', lambda: offline)
        assert reader.get_page(event, 2, v1) == expected
        v2 = publisher.publish_snapshot(event).version
        assert reader.get_page(event).version == v2
        offline.close()
    # Після відновлення Redis все ще містить повний, але застарілий v1.
    assert redis.get(tip) == str(v1)
    assert reader.get_page(event).version == v2
    assert redis.get(tip) == str(v2)
    assert all(redis.exists(snapshot_cache.page_key(event, v2, n)) for n in (1, 2))
    assert reader.get_page(event, 2, v1) == expected
    redis.set(tip, str(v2 + 100))  # пошкоджений покажчик не є джерелом версій
    assert reader.get_page(event).version == v2 and redis.get(tip) == str(v2)
    metrics = reader.metrics()
    assert metrics['competition_snapshot_cache_hits_total'] > 0
    assert metrics['competition_snapshot_cache_misses_total'] > 0
    with monkeypatch.context() as mp:
        mp.setenv('LEADERBOARD_READ_MODE', 'postgres')
        sql_reader = LeaderboardReader()
        assert sql_reader.get_page(event, 2, v1) == expected
        assert sql_reader.metrics() == {'competition_snapshot_cache_hits_total': 0,
                                        'competition_snapshot_cache_misses_total': 1}


def test_partial_cache_never_promoted(event, monkeypatch):
    with db.connect() as tx:
        entries(tx, event, 'ABC')
    publisher = LeaderboardPublisher()
    first = publisher.publish_snapshot(event)
    redis = snapshot_cache.client()
    latest = snapshot_cache.latest_key(event)
    promote = redis.eval
    # Імітуємо витіснення одного справжнього ключа після запису сторінок, до latest.
    with monkeypatch.context() as mp:
        def evict_then_promote(*args):
            assert redis.get(latest) == str(first.version)
            redis.delete(snapshot_cache.page_key(event, first.version + 1, 2))
            return promote(*args)
        mp.setattr(redis, 'eval', evict_then_promote)
        second = publisher.publish_snapshot(event)
    assert redis.get(latest) == str(first.version)
    assert LeaderboardReader().get_page(event).version == second.version
    assert redis.get(latest) == str(second.version)
    assert redis.exists(snapshot_cache.page_key(event, second.version, 2))


def test_delayed_cache_writer_after_newer_commit(event, monkeypatch):
    first_committed, resume = Event(), Event()
    restore = snapshot_cache.restore_latest

    def delayed(redis, event_id, page=1):
        if current_thread() is not main_thread():
            first_committed.set()
            assert resume.wait(timeout=5)
        restore(redis, event_id, page)

    monkeypatch.setattr(snapshot_cache, 'restore_latest', delayed)
    publisher = LeaderboardPublisher()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(publisher.publish_snapshot, event)
        try:
            assert first_committed.wait(timeout=5)
            newer = publisher.publish_snapshot(event)
            # Самого порівняння двох чисел у Redis недостатньо після втрати latest.
            snapshot_cache.client().delete(snapshot_cache.latest_key(event))
        finally:
            resume.set()
        older = future.result(timeout=5)
    assert older.version + 1 == newer.version
    assert snapshot_cache.client().get(snapshot_cache.latest_key(event)) == str(newer.version)


def test_expected_ingress_and_restarted_run_barrier(event, monkeypatch):
    finalizer = EventFinalizer()
    with db.connect() as tx:
        run(tx, event, 'A', 'a1', 'drained')
        run(tx, event, 'A', 'a2', 'drained')
        expire(tx, event)
    assert not finalizer.try_finalize(event)  # два запуски A не заміняють B
    with db.connect() as tx:
        run(tx, event, 'B', 'b1', 'drained')
        run(tx, event, 'A', 'a3', 'draining')
    assert not finalizer.try_finalize(event)
    with db.connect() as tx:
        tx.execute("UPDATE ingress_runs SET status='drained' WHERE ingress_run_id=%s", (f'{event}:a3',))
    assert not finalizer.try_finalize(event)  # немає мітки підтвердження
    with db.connect() as tx:
        tx.execute('UPDATE ingress_runs SET drained_at=now() WHERE ingress_run_id=%s', (f'{event}:a3',))
    monkeypatch.setenv('EXPECTED_INGRESS_IDS', 'A,B,C')
    assert not EventFinalizer().try_finalize(event)  # відсутній очікуваний C
    with db.connect() as tx:
        run(tx, event, 'C', 'c1', 'drained')
        tx.execute("UPDATE events SET end_at=now()+interval '1 day' WHERE event_id=%s", (event,))
    with pytest.raises(FinalizationBlocked):
        LeaderboardPublisher().publish_snapshot(event, final=True)
    with db.connect() as tx:
        expire(tx, event)
    assert EventFinalizer().try_finalize(event)


def test_t12_queue_then_concurrent_finalization_and_journal(event):
    data = json.loads(EXAMPLES.read_text(encoding='utf-8'))
    # Усі позначки receive у вікні до перенесеного тестового дедлайну.
    shift = datetime.now(timezone.utc) - timedelta(days=1) - datetime.fromisoformat(data['event']['end_at'])
    facts = [CheckedSubmission.model_validate({**raw, 'event_id': event,
             **{k: f'{event}:{raw[k]}' for k in ('task_id', 'entry_id', 'submission_id')},
             'received_at': datetime.fromisoformat(raw['received_at']) + shift}) for raw in data['checked_facts']]
    with db.connect() as tx:
        entries(tx, event, sorted({f.entry_id.split(':')[-1] for f in facts}))
        task(tx, event, 'A', data['scoring'])
        for fact in facts:
            receive(tx, fact)
        expire(tx, event)
        run(tx, event, 'A', 'ra', 'drained')
        run(tx, event, 'B', 'rb', 'drained')
    publisher, finalizer = LeaderboardPublisher(), EventFinalizer()
    preview = publisher.publish_snapshot(event)
    assert not finalizer.try_finalize(event)  # усі drained, але всі спроби pending
    with db.connect() as tx:
        for fact in facts[:-1]:
            check(tx, fact)
        tx.execute("UPDATE submissions SET status='processing_error' WHERE submission_id=%s", (facts[-1].submission_id,))
    assert not finalizer.try_finalize(event)  # pending немає, залишилася технічна помилка
    with db.connect() as worker:
        check(worker, facts[-1])
        assert not finalizer.try_finalize(event)  # останній результат ще не committed
        assert worker.execute('SELECT state FROM events WHERE event_id=%s', (event,)).fetchone() == ('finalizing',)
        assert not LeaderboardReader().get_page(event).final
    gate = Barrier(4)

    def publish(final):
        gate.wait(timeout=5)
        return LeaderboardPublisher().publish_snapshot(event, final=final)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(publish, [True, False, True, True]))
    finals = {result.snapshot_id for result in results if result.final}
    assert len(finals) == 1
    assert finalizer.try_finalize(event)  # повтор або наступна ітерація процесу
    last = publisher.publish_snapshot(event, final=False)
    assert last.final and {last.snapshot_id} == finals
    assert LeaderboardReader().get_page(event, 1, preview.version).final is False
    with db.connect() as tx:
        assert tx.execute('SELECT count(*) FILTER (WHERE final),max(version) FROM leaderboard_snapshots '
                          'WHERE event_id=%s', (event,)).fetchone() == (1, last.version)
        assert tx.execute('SELECT state FROM events WHERE event_id=%s', (event,)).fetchone() == ('finished',)
    # Незалежний оракул читає лише журнал, конфігурацію та довговічні результати.
    report = reconcile(event, {f.submission_id for f in facts})
    assert report['differences'] == []
    assert (report['attempts'], report['solves'], report['points']) == (5, 3, 318)


def test_concurrent_preliminary_versions(event):
    gate = Barrier(4)

    def compete(_):
        gate.wait(timeout=5)
        return LeaderboardPublisher().publish_snapshot(event).version

    with ThreadPoolExecutor(max_workers=4) as pool:
        versions = sorted(pool.map(compete, range(4)))
    assert versions == [1, 2, 3, 4]
    assert snapshot_cache.client().get(snapshot_cache.latest_key(event)) == '4'
    assert LeaderboardReader().get_page(event).version == 4


def test_inflight_restart_registration_blocks_finalization(event):
    with db.connect() as tx:
        run(tx, event, 'A', 'a1', 'drained')
        run(tx, event, 'B', 'b1', 'drained')
        expire(tx, event)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.connect() as registrar:
            run(registrar, event, 'A', 'a2', 'accepting')
            result = pool.submit(EventFinalizer().try_finalize, event)
            # PG підтверджує саме очікування нашого незавершеного FK, а не лише
            # одночасний старт потоків Python. Після COMMIT координатор побачить a2.
            deadline = time.monotonic() + 5
            while not registrar.execute('''SELECT EXISTS (
                    SELECT FROM pg_locks l WHERE NOT l.granted AND
                    pg_backend_pid() = ANY(pg_blocking_pids(l.pid)))''').fetchone()[0]:
                assert not result.done() and time.monotonic() < deadline
                time.sleep(0.005)
        assert result.result(timeout=5) is False
    with db.connect() as tx:
        assert tx.execute('SELECT count(*) FROM leaderboard_snapshots WHERE event_id=%s', (event,)).fetchone() == (0,)
