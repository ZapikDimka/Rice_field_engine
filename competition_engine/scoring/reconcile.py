"""Звірка P4: лише SELECT, без ScoreLedger, Redis та коду побудови знімків."""
import argparse
import json
from collections import defaultdict
from pathlib import Path

from .db import connect


def reconcile(event_id: str, receipts: set[str] | None = None) -> dict:
    with connect() as tx:
        tx.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        event = tx.execute('SELECT state,config_version FROM events WHERE event_id=%s', (event_id,)).fetchone()
        if not event:
            raise ValueError(f'Подію {event_id} не знайдено')
        args = (event_id,)
        attempts = tx.execute('SELECT task_id,entry_id,submission_id,received_at,ingress_id,status,correct '
                              'FROM submissions WHERE event_id=%s', args).fetchall()
        configs = tx.execute('SELECT task_id,scoring_config,config_version FROM tasks WHERE event_id=%s', args).fetchall()
        entries = tx.execute('SELECT entry_id,display_name FROM entries WHERE event_id=%s', args).fetchall()
        stored = tx.execute('SELECT task_id,entry_id,earliest_correct_submission_id FROM solves WHERE event_id=%s', args).fetchall()
        summaries = tx.execute('SELECT task_id,unique_solves,winner_entry_id,first_submission_id '
                               'FROM task_scores WHERE event_id=%s', args).fetchall()
        snapshot = tx.execute("SELECT snapshot_id,version,final FROM leaderboard_snapshots WHERE event_id=%s "
                              "AND status='ready' ORDER BY version DESC LIMIT 1", args).fetchone()
        actual = tx.execute('SELECT entry_id,display_name,points,firsts,solves,rank FROM leaderboard_snapshot_rows '
                            'WHERE snapshot_id=%s ORDER BY rank,entry_id COLLATE "C"', (snapshot[0],)).fetchall() if snapshot else []

    errors = []
    if event[0] != 'finished' or not snapshot or not snapshot[2]:
        errors.append('Немає завершеної події з готовим фінальним знімком')
    missing = sorted((receipts or set()) - {r[2] for r in attempts})
    if missing:
        errors.append({'втрачені_квитанції': missing})
    minima = defaultdict(dict)
    correct_count = 0
    for task, entry, submission, at, ingress, status, correct in attempts:
        if not ((status in ('correct', 'already_solved') and correct is True) or
                (status == 'incorrect' and correct is False)):
            errors.append({'невизначений_або_суперечливий_результат': submission, 'status': status})
        if correct:
            correct_count += 1
            key = at, ingress, submission
            minima[task][entry] = min(key, minima[task].get(entry, key))
    expected_solves = {(task, entry, key[2]) for task, by_entry in minima.items() for entry, key in by_entry.items()}
    if expected_solves != set(stored):
        errors.append({'відсутні_solve': sorted(expected_solves - set(stored)), 'зайві_solve': sorted(set(stored) - expected_solves)})
    scores = {entry: [0, 0, 0] for entry, _ in entries}
    expected_scores = {}
    winners = {}
    for task, config, version in configs:
        if version != event[1]:
            errors.append({'невідповідна_версія_конфігурації': task})
        by_entry = minima[task]
        n = len(by_entry)
        if not n:
            continue
        first = min(by_entry, key=by_entry.get)
        winners[task] = first
        expected_scores[task] = (n, first, by_entry[first][2])
        for entry in by_entry:
            is_first = entry == first
            value = config['first_points'] if is_first else max(config['floor'], config['base_points'] - (n - 2) * config['decay'])
            scores[entry][0] += value
            scores[entry][1] += int(is_first)
            scores[entry][2] += 1
    actual_scores = {task: (n, first, submission) for task, n, first, submission in summaries if (n, first, submission) != (0, None, None)}
    if expected_scores != actual_scores:
        errors.append({'очікуваний_стан_завдань': expected_scores, 'фактичний_стан_завдань': actual_scores})
    ordered = sorted(entries, key=lambda e: (*(-x for x in scores[e[0]]), e[0]))
    expected = []
    previous = None
    for place, (entry, name) in enumerate(ordered, 1):
        if scores[entry] != previous:
            rank, previous = place, scores[entry]
        expected.append((entry, name, *scores[entry], rank))
    if expected != actual:
        errors.append({'відсутні_рядки': sorted(set(expected) - set(actual)), 'зайві_рядки': sorted(set(actual) - set(expected))})
    return {'event_id': event_id, 'snapshot_version': snapshot[1] if snapshot else None,
            'attempts': len(attempts), 'correct_attempts': correct_count, 'solves': len(stored),
            'winners': winners, 'rows': len(actual), 'points': sum(row[2] for row in actual),
            'acknowledged_checked': len(receipts) if receipts is not None else None, 'differences': errors}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('event_id')
    parser.add_argument('--receipts', type=Path, help='JSON-масив зовнішніх підтверджених ID квитанцій')
    args = parser.parse_args()
    ids = json.loads(args.receipts.read_text(encoding='utf-8-sig')) if args.receipts else None
    if ids is not None and (not isinstance(ids, list) or not all(isinstance(s, str) and s for s in ids)):
        parser.error('Очікується JSON-масив непорожніх рядків')
    report = reconcile(args.event_id, set(ids) if ids is not None else None)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(bool(report['differences']))
