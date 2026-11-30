"""Локальний клієнт CheckedFactSink і ProgressPort. Не маршрут FastAPI і не перевірник прапорів."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from psycopg.types.json import Jsonb

from competition_engine.contracts.ports import CheckedFactSink, ProgressPort
from competition_engine.contracts.types import CheckedSubmission
from competition_engine.scoring.db import connect
from competition_engine.scoring.finalize import EventFinalizer
from competition_engine.scoring.ledger import ScoreLedger
from competition_engine.scoring.publisher import LeaderboardPublisher
from competition_engine.scoring.query import LeaderboardReader

EXAMPLES = Path(__file__).resolve().parents[2] / 'examples'


def seed(event_id='E1', elapsed=False):
    data = json.loads((EXAMPLES / 'Competition_Contract_Examples.json').read_text(encoding='utf-8'))
    boundary = json.loads((EXAMPLES / 'Boundary_Examples.json').read_text(encoding='utf-8'))
    event = data['event']
    prefix = '' if event_id == event['event_id'] else f'{event_id}:'
    deadline = datetime.fromisoformat(event['end_at'])
    names = {r['entry_id']: r['display_name'] for r in boundary['leaderboard']['rows']}
    facts = data['checked_facts']
    # Один імпортер на подію; звичайний worker цього блокування не потребує.
    with connect() as control:
        control.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))', (event_id,))
        with connect() as tx:
            if not tx.execute("SELECT 1 FROM scoring_migrations WHERE name='tests/profile/external.sql'").fetchone():
                raise RuntimeError('Seed дозволено лише в автономній тестовій схемі')
            end = datetime.now(timezone.utc) - timedelta(seconds=1) if elapsed else deadline
            tx.execute('INSERT INTO events(event_id,end_at) VALUES (%s,%s) ON CONFLICT DO NOTHING', (event_id, end))
            end, = tx.execute('SELECT end_at FROM events WHERE event_id=%s', (event_id,)).fetchone()
            for entry, name in names.items():
                tx.execute('INSERT INTO entries(entry_id,event_id,display_name) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING',
                           (prefix + entry, event_id, name))
            for task in data['tasks']:
                tx.execute('INSERT INTO tasks(task_id,event_id,scoring_config) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING',
                           (prefix + task['task_id'], event_id, Jsonb(data['scoring'])))
            for ingress in {f['ingress_id'] for f in facts}:
                tx.execute("INSERT INTO ingress_runs(ingress_run_id,event_id,ingress_id,status) "
                           "VALUES (%s,%s,%s,'draining') ON CONFLICT DO NOTHING", (f'{event_id}:{ingress}', event_id, ingress))
        ledger = ScoreLedger()
        checked_fact_sink: CheckedFactSink = ledger  # точка складання worker
        progress_reader: ProgressPort = ledger       # точка складання каталогу
        publisher, reader = LeaderboardPublisher(), LeaderboardReader()
        for raw, oracle in zip(facts, data['expected_after_each_fact'], strict=True):
            fact = CheckedSubmission.model_validate({**raw, 'event_id': event_id,
                **{k: prefix + raw[k] for k in ('entry_id', 'task_id', 'submission_id')},
                'received_at': datetime.fromisoformat(raw['received_at']) + (end - deadline)})
            with connect() as tx:
                inserted = tx.execute('INSERT INTO submissions(submission_id,event_id,task_id,entry_id,received_at,ingress_id) '
                                      'VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING submission_id',
                                      (fact.submission_id,event_id,fact.task_id,fact.entry_id,fact.received_at,fact.ingress_id)).fetchone()
                if not inserted:
                    print(f'{fact.submission_id}: вже імпортовано')
                    continue
                result = checked_fact_sink.apply_checked(fact, tx)
                status = ('correct' if result.new_solve else 'already_solved') if fact.correct else 'incorrect'
                tx.execute('UPDATE submissions SET status=%s,correct=%s,checked_at=now() WHERE submission_id=%s',
                           (status, fact.correct, fact.submission_id))
            progress = progress_reader.get_solved_tasks(event_id, fact.entry_id)
            snap = publisher.publish_snapshot(event_id, final=False)
            board = reader.get_page(event_id, 1, snap.version)
            rows = list(board.rows)
            for page in range(2, (board.total_entries + board.page_size - 1) // board.page_size + 1):
                rows.extend(reader.get_page(event_id, page, snap.version).rows)
            points = {r.entry_id.removeprefix(prefix): r.points for r in rows if r.solves}
            first, = [r.entry_id.removeprefix(prefix) for r in rows if r.firsts]
            if (raw['submission_id'], first, points) != (oracle['after'], oracle['first'], oracle['points']):
                raise AssertionError((raw, points, first, oracle))
            print(f'{fact.submission_id}: {status}; first blood = {first}; бали {points}; '
                  f'прогрес {fact.entry_id}: {progress.solved_tasks}; v{snap.version}')
        with connect() as tx:
            tx.execute("UPDATE ingress_runs SET status='drained',drained_at=now() WHERE event_id=%s AND status<>'drained'",
                       (event_id,))
        EventFinalizer().try_finalize(event_id)
    print(f'Рейтинг: /events/{event_id}/leaderboard/view')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--event', default='E1', help='Інший ID для повторної демонстрації без очищення')
    parser.add_argument('--elapsed', action='store_true', help='Лише фікстура: пересунути все вікно в минуле для P4')
    args = parser.parse_args()
    seed(args.event, args.elapsed)
