"""Точка складання integrated без БД: маршрутизація за шляхом, спільний lifespan, адаптер заліку для worker."""
import asyncio
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from competition_engine.catalog.runtime import build_catalog, create_app as create_catalog_app
from competition_engine.contracts import models as intake
from competition_engine.contracts import types as scoring
from competition_engine.integrated.app import IntegratedApp
from competition_engine.integrated.scoring_sink import LedgerFactSink, to_numeric_dollar
from competition_engine.intake.api import app as intake_app
from competition_engine.scoring.runtime import app as scoring_app
from tests.catalog_doubles import FixtureProgressReader

ROOT = Path(__file__).resolve().parents[2]
# Каталог і приймання мають однакові проби стану; на вузлі integrated відповідає каталог.
SHARED_PROBES = {'/health/live', '/health/ready'}


def paths(app: FastAPI) -> set[str]:
    return {re.sub(r'\{[^}]+\}', 'id-1', route.path) for route in app.routes if isinstance(route, APIRoute)}


def test_every_module_route_reaches_its_owner():
    catalog_app = create_catalog_app(build_catalog(progress_reader=FixtureProgressReader(), object_store=object(),
                                                   session_secret=b's' * 32))
    node = IntegratedApp(catalog_app, intake_app, scoring_app, None, 'A')

    assert paths(intake_app) - SHARED_PROBES
    for path in paths(intake_app) - SHARED_PROBES:
        assert node.route(path) == (intake_app, path), path
    for path in paths(scoring_app) - {'/metrics'}:
        assert node.route(path) == (scoring_app, path), path
    assert node.route('/metrics/leaderboard') == (scoring_app, '/metrics')
    for path in paths(catalog_app):
        assert node.route(path) == (catalog_app, path), path
    assert paths(catalog_app) >= SHARED_PROBES


def _plain(name: str):
    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'text/plain')]})
        await send({'type': 'http.response.body', 'body': f"{name} {scope['path']}".encode()})
    return app


def test_dispatch_rewrites_scoring_metrics_and_marks_the_node():
    client = TestClient(IntegratedApp(_plain('catalog'), _plain('intake'), _plain('scoring'), None, 'B'))
    for path, expected in (('/metrics/leaderboard', 'scoring /metrics'), ('/metrics', 'intake /metrics'),
                           ('/events/E1/leaderboard/view', 'scoring /events/E1/leaderboard/view'),
                           ('/tasks/T1/submissions', 'intake /tasks/T1/submissions'),
                           ('/tasks/T1', 'catalog /tasks/T1'), ('/ui', 'catalog /ui')):
        response = client.get(path)
        assert response.text == expected
        assert response.headers['x-ingress-id'] == 'B'


def test_lifespan_starts_ticker_after_modules_and_stops_it_first():
    journal = []

    def module(name: str) -> FastAPI:
        @asynccontextmanager
        async def lifespan(app):
            journal.append(f'{name} up')
            yield
            journal.append(f'{name} down')
        return FastAPI(lifespan=lifespan)

    class Ticker:
        async def run_forever(self):
            journal.append('ticker up')
            try:
                await asyncio.Event().wait()
            finally:
                journal.append('ticker down')

    node = IntegratedApp(module('catalog'), module('intake'), module('scoring'), Ticker(), 'A')
    with TestClient(node):
        pass
    assert journal == ['catalog up', 'intake up', 'scoring up', 'ticker up',
                       'ticker down', 'scoring down', 'intake down', 'catalog down']


def test_placeholders_become_numbered_and_ledger_sql_has_no_other_percent():
    assert to_numeric_dollar('SELECT %s, %s WHERE a=%s') == 'SELECT $1, $2 WHERE a=$3'
    ledger = (ROOT / 'competition_engine/scoring/ledger.py').read_text(encoding='utf-8')
    # Оболонка не екранує %: будь-який інший % у SQL ledger-а зламав би заміну.
    assert not re.search(r'%(?!s)', ledger)


async def test_sink_runs_ledger_on_worker_connection_and_converts_types():
    executed = []

    class Result:
        def fetchone(self):
            return (7,)

    class Connection:
        def exec_driver_sql(self, sql, params):
            executed.append((sql, params))
            return Result()

    class SyncSession:
        def connection(self):
            return Connection()

    class Session:
        async def run_sync(self, fn):
            return fn(SyncSession())

    class Tx:
        session = Session()

    class Ledger:
        def apply_checked(self, fact, tx):
            assert isinstance(fact, scoring.CheckedSubmission)
            self.fact = fact
            count = tx.execute('SELECT unique_solves FROM task_scores WHERE event_id=%s AND task_id=%s',
                               (fact.event_id, fact.task_id)).fetchone()[0]
            return scoring.ApplyResult(new_solve=True, winner_changed=False, unique_solves=count)

    ledger = Ledger()
    fact = intake.CheckedSubmission(event_id='E1', task_id='A', entry_id='G1', submission_id='S1', ingress_id='B',
                                    received_at=datetime(2026, 12, 1, 18, 5, tzinfo=timezone.utc), correct=True)
    result = await LedgerFactSink(ledger).apply_checked(fact, Tx())

    assert result == intake.ApplyResult(new_solve=True, winner_changed=False, unique_solves=7)
    assert ledger.fact.model_dump(mode='json') == fact.model_dump(mode='json')
    assert ledger.fact.received_at == fact.received_at
    assert executed == [('SELECT unique_solves FROM task_scores WHERE event_id=$1 AND task_id=$2', ('E1', 'A'))]
