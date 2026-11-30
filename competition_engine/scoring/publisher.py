import os
from uuid import uuid4

from redis.exceptions import RedisError

from competition_engine.contracts.types import LeaderboardSnapshot
from . import db, snapshot_cache
from .snapshot_store import SnapshotNotFound, find_snapshot

DEFAULT_LEADERBOARD_PAGE_SIZE = 50


class FinalizationBlocked(Exception):
    """Дедлайн не минув або не всі результати та запуски відомі."""


# ЄДИНИЙ оператор читає живі entries, solves, task_scores та опубліковану конфігурацію:
# його MVCC-зріз узгоджений і при READ COMMITTED. Ранг не враховує ID.
_BUILD_ROWS = '''
WITH totals AS (
    SELECT e.entry_id, e.display_name,
           sum(CASE WHEN s.task_id IS NULL THEN 0
                    WHEN sc.winner_entry_id = s.entry_id THEN (t.scoring_config->>'first_points')::bigint
                    ELSE sc.ordinary_value END) AS points,
           count(*) FILTER (WHERE s.entry_id = sc.winner_entry_id) AS firsts,
           count(s.task_id) AS solves
    FROM entries e
    LEFT JOIN solves s ON (s.event_id, s.entry_id) = (e.event_id, e.entry_id)
    LEFT JOIN task_scores sc ON (sc.event_id, sc.task_id) = (s.event_id, s.task_id)
    LEFT JOIN tasks t ON (t.event_id, t.task_id) = (s.event_id, s.task_id)
    WHERE e.event_id = %s GROUP BY e.entry_id, e.display_name
)
INSERT INTO leaderboard_snapshot_rows(snapshot_id, entry_id, display_name, points, firsts, solves, rank)
SELECT %s, entry_id, display_name, points, firsts, solves,
       rank() OVER (ORDER BY points DESC, firsts DESC, solves DESC) FROM totals
'''

# Кожен вузол реєструє запуск до приймання та підтверджує drained лише після commit
# останнього вчасного запиту. Термінальний стан запуску незворотний. Враховуємо й
# попередні запуски того самого вузла: один здоровий рестарт не заміняє зниклий.
_BARRIER = '''
SELECT NOT EXISTS (
    SELECT 1 FROM unnest(%s::text[]) AS expected(ingress_id)
    WHERE NOT EXISTS (SELECT FROM ingress_runs r
                      WHERE r.event_id = %s AND r.ingress_id = expected.ingress_id)
) AND NOT EXISTS (
    SELECT FROM ingress_runs WHERE event_id = %s AND (status <> 'drained' OR drained_at IS NULL)
) AND NOT EXISTS (
    SELECT FROM submissions WHERE event_id = %s AND status IN ('pending', 'processing_error')
)
'''


class LeaderboardPublisher:
    def __init__(self):
        self.page_size = int(os.getenv('LEADERBOARD_PAGE_SIZE', str(DEFAULT_LEADERBOARD_PAGE_SIZE)))
        if self.page_size < 1:
            raise ValueError('LEADERBOARD_PAGE_SIZE має бути додатним')
        self.expected_ingress_ids = [name.strip() for name in os.getenv('EXPECTED_INGRESS_IDS', 'A,B').split(',')]
        if not all(self.expected_ingress_ids):
            raise ValueError('EXPECTED_INGRESS_IDS має містити непорожні ідентифікатори вузлів')

    def publish_snapshot(self, event_id: str, final: bool = False) -> LeaderboardSnapshot:
        with db.connect() as tx:
            # Звичайний видавець не заважає FK-перевіркам worker-а. При фіналізації
            # FOR UPDATE додатково дочікується реєстрацій ingress_run (FK на events).
            lock = 'FOR UPDATE' if final else 'FOR NO KEY UPDATE'
            event = tx.execute('SELECT state, end_at <= clock_timestamp() FROM events '
                               'WHERE event_id = %s ' + lock, (event_id,)).fetchone()
            if not event or event[0] == 'draft':
                raise SnapshotNotFound('Опубліковану подію не знайдено')
            previous = find_snapshot(tx, event_id)
            if previous and previous.snapshot.final:
                snapshot = previous.snapshot
            else:
                if event[0] == 'finished':
                    raise RuntimeError('Завершена подія не має фінального знімка')
                if final and (not event[1] or not tx.execute(
                    _BARRIER, (self.expected_ingress_ids, event_id, event_id, event_id)
                ).fetchone()[0]):
                    raise FinalizationBlocked('Дедлайн, бар’єр приймання або черга не дозволяють завершити подію')
                version = previous.snapshot.version + 1 if previous else 1
                snapshot_id = str(uuid4())
                built_at = tx.execute('''
                    INSERT INTO leaderboard_snapshots(snapshot_id,event_id,version,final,status,page_size)
                    VALUES (%s,%s,%s,%s,'building',%s) RETURNING built_at
                ''', (snapshot_id, event_id, version, final, self.page_size)).fetchone()[0]
                count = tx.execute(_BUILD_ROWS, (event_id, snapshot_id)).rowcount
                tx.execute("UPDATE leaderboard_snapshots SET status='ready', total_entries=%s WHERE snapshot_id=%s",
                           (count, snapshot_id))
                if final:
                    tx.execute("UPDATE events SET state='finished' WHERE event_id=%s", (event_id,))
                snapshot = LeaderboardSnapshot(snapshot_id=snapshot_id, event_id=event_id, version=version,
                                               built_at=built_at, final=final, status='ready')
        try:
            snapshot_cache.restore_latest(snapshot_cache.client(), event_id)
        except RedisError:
            # COMMIT уже відбувся; читач відновить копію з БД без повторного заліку.
            pass
        return snapshot
