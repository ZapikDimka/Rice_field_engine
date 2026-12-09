"""Точка складання публічного HTTP та окремого процесу публікації."""
import logging
import os
import sys
import time
from typing import Annotated
from uuid import uuid4

from fastapi import FastAPI, Path as PathParam, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from competition_engine.ui import mount_ui_assets, ui_templates
from psycopg import OperationalError

from competition_engine.contracts.types import LeaderboardPage
from .db import connect
from .finalize import EventFinalizer
from .publisher import LeaderboardPublisher
from .query import LeaderboardReader, SnapshotNotFound

app = FastAPI(title='Публічний рейтинг')
mount_ui_assets(app)
leaderboard_reader = LeaderboardReader()
templates = ui_templates('scoring')
EventID = Annotated[str, PathParam(min_length=1, max_length=128)]
Positive = Annotated[int, Query(ge=1)]


def error(status: int, reason: str, message: str):
    return JSONResponse(status_code=status, content={
        'reason_code': reason, 'message': message, 'request_id': uuid4().hex,
    })


@app.exception_handler(SnapshotNotFound)
async def missing(request: Request, exc: SnapshotNotFound):
    return error(404, 'not_found', str(exc))


@app.exception_handler(OperationalError)
async def unavailable(request: Request, exc: OperationalError):
    return error(503, 'service_unavailable', 'База рейтингу тимчасово недоступна.')


@app.exception_handler(RequestValidationError)
async def invalid(request: Request, exc: RequestValidationError):
    message = 'Перевірте ідентифікатор події, номер сторінки та версію.'
    if request.scope.get('endpoint') is leaderboard_page:
        return _render_board(request, request.path_params['event_id'], 422, error=message)
    return error(422, 'invalid_input', message)


@app.get('/events/{event_id}/leaderboard', response_model=LeaderboardPage, operation_id='get_leaderboard')
def get_leaderboard(event_id: EventID, page: Positive = 1, version: Positive | None = None):
    return leaderboard_reader.get_page(event_id, page, version)


def _render_board(request: Request, event_id: str, status: int, **fields):
    context = {'event_id': event_id, 'integrated': os.getenv('DEPLOYMENT_PROFILE') == 'integrated', **fields}
    return templates.TemplateResponse(
        request=request, name='leaderboard_page.html', context=context, status_code=status,
        headers={'Cache-Control': 'no-cache'},
    )


@app.get('/events/{event_id}/leaderboard/view', response_class=HTMLResponse, include_in_schema=False)
def leaderboard_page(request: Request, event_id: EventID, page: Positive = 1, version: Positive | None = None):
    try:
        board = leaderboard_reader.get_page(event_id, page, version)
    except SnapshotNotFound as exc:
        return _render_board(request, event_id, 404, error=str(exc))
    except OperationalError:
        return _render_board(request, event_id, 503, error='База рейтингу тимчасово недоступна.')
    return _render_board(request, event_id, 200, board=board)


@app.get('/metrics', include_in_schema=False)
def metrics():
    return leaderboard_reader.metrics()


def publish_loop():
    interval = int(os.getenv('PUBLISH_INTERVAL_MS', '1000')) / 1000
    if interval <= 0:
        raise ValueError('PUBLISH_INTERVAL_MS має бути додатним')
    publisher, finalizer = LeaderboardPublisher(), EventFinalizer()
    while True:
        start = time.monotonic()
        with connect() as tx:
            events = tx.execute("SELECT event_id, end_at <= now() FROM events "
                                "WHERE published_at IS NOT NULL AND state IN ('live','finalizing') "
                                "ORDER BY event_id").fetchall()
        for event_id, elapsed in events:
            if not elapsed or not finalizer.try_finalize(event_id):
                publisher.publish_snapshot(event_id, final=False)
        time.sleep(max(0, interval - (time.monotonic() - start)))


if __name__ == '__main__':
    if sys.argv[1:] != ['publish']:
        sys.exit('Аргумент: publish')
    logging.basicConfig(level=logging.INFO)
    publish_loop()
