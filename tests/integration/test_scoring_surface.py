import json
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from competition_engine.scoring.db import connect
from competition_engine.scoring.publisher import LeaderboardPublisher
from competition_engine.scoring.reconcile import reconcile
from competition_engine.scoring.runtime import app
from tests.profile.demo import seed


SCHEMA = json.loads((Path(__file__).resolve().parents[2] / 'contracts/types.schema.json').read_text('utf-8'))


def validate(name, body):
    Draft202012Validator({'$defs': SCHEMA['$defs'], '$ref': '#/$defs/' + name},
                         format_checker=FormatChecker()).validate(body)


def test_http_distinguishes_missing_empty_and_pinned_versions():
    event = 'http-' + uuid4().hex
    url = f'/events/{event}/leaderboard'
    client = TestClient(app)
    with connect() as tx:
        tx.execute("INSERT INTO events(event_id,end_at) VALUES (%s,now()+interval '1 day')", (event,))
    for params in ({}, {'version': 8}):
        response = client.get(url, params=params)
        assert response.status_code == 404
        validate('ErrorResponse', response.json())
        assert response.json()['reason_code'] == 'not_found'
    publisher = LeaderboardPublisher()
    empty = publisher.publish_snapshot(event, final=False)
    with connect() as tx:
        tx.execute('INSERT INTO entries(entry_id,event_id,display_name) VALUES (%s,%s,%s)', (event, event, '<b>Команда</b>'))
    full = publisher.publish_snapshot(event, final=False)
    for version, count in [(empty.version, 0), (full.version, 1)]:
        response = client.get(url, params={'version': version, 'page': 1})
        assert response.status_code == 200
        data = response.json()
        validate('LeaderboardPage', data)
        assert (data['version'], data['total_entries'], len(data['rows'])) == (version, count, count)
    assert client.get(url, params={'version': full.version + 1}).status_code == 404
    for params in ({'page': 0}, {'version': 0}):
        response = client.get(url, params=params)
        assert response.status_code == 422
        validate('ErrorResponse', response.json())
    html = client.get(url + '/view').text
    assert '&lt;b&gt;Команда&lt;/b&gt;' in html and '<b>Команда</b>' not in html


def test_p4_compares_journal_to_committed_final_rows():
    event = 'p4-' + uuid4().hex
    seed(event, elapsed=True)
    receipts = {f'{event}:S{i}' for i in range(1, 6)}
    good = reconcile(event, receipts)
    assert good['differences'] == []
    assert (good['attempts'], good['correct_attempts'], good['solves'], good['points']) == (5, 4, 3, 318)
    # Власна одноразова подія: доводимо, що звірка знаходить зіпсований рядок та втрачену квитанцію.
    with connect() as tx:
        tx.execute('UPDATE leaderboard_snapshot_rows r SET points=points+1 FROM leaderboard_snapshots s '
                   'WHERE r.snapshot_id=s.snapshot_id AND s.event_id=%s AND s.final AND r.rank=1', (event,))
    differences = reconcile(event, receipts | {'відсутня-квитанція'})['differences']
    assert any(d.get('втрачені_квитанції') == ['відсутня-квитанція'] for d in differences)
    assert any(d.get('зайві_рядки') and d.get('відсутні_рядки') for d in differences)
