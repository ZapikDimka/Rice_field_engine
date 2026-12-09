"""Вузол API профілю integrated (api-a, api-b): каталог, приймання й рейтинг в одному процесі.

Запуск: uvicorn --factory competition_engine.integrated.app:create_app

Іменовані об'єкти точки складання (архітектура, §2): score_ledger є і progress_reader каталогу, і
checked_fact_sink worker-а (див. integrated/worker.py); catalog_access, task_config_reader, session_service
приймання отримує від каталогу. Маршрути модулів не змінюються: запит передається застосунку-власнику за
шляхом (таблиця §9). Окремо від решти /metrics рейтингу доступний як /metrics/leaderboard.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from uuid import uuid4

from fastapi import FastAPI
from starlette.responses import JSONResponse

from competition_engine.catalog.intake_bridge import (
    AsyncAuditWriter, AsyncCatalogAccess, AsyncTaskConfigReader, CatalogSessionResolver,
)
from competition_engine.catalog.runtime import build_catalog, create_app as create_catalog_app
from competition_engine.config import Settings, get_settings
from competition_engine.intake.api import create_intake_app
from competition_engine.intake.db import DatabaseManager
from competition_engine.scoring.ledger import ScoreLedger
from .lifecycle import IntegratedSubmissionRepository, LifecycleTicker
from .recovery import IngressOwnership

log = logging.getLogger('competition.integrated')

# Маршрути приймання (intake/api.py) і рейтингу (scoring/runtime.py); решта належить каталогу.
INTAKE_PATH = re.compile(
    r'^/(tasks/[^/]+/submissions|submissions(/.*)?|events/[^/]+/(submissions(/.*)?|monitor(/view)?)|metrics)/?$')
SCORING_PATH = re.compile(r'^/events/[^/]+/leaderboard(/view)?/?$')
SCORING_METRICS_PATH = '/metrics/leaderboard'


class IntegratedApp:
    """ASGI-диспетчер за шляхом; спільний lifespan підзастосунків і годинника життєвого циклу."""

    def __init__(self, catalog_app: FastAPI, intake_app: FastAPI, scoring_app: FastAPI,
                 ticker: LifecycleTicker | None, ingress_id: str, owner: IngressOwnership | None = None) -> None:
        self.catalog_app, self.intake_app, self.scoring_app = catalog_app, intake_app, scoring_app
        self._ticker = ticker
        self._owner = owner
        self._ready = False
        self._ingress_header = (b'x-ingress-id', ingress_id.encode('ascii'))

    def route(self, path: str):
        """Застосунок-власник і шлях для нього."""
        if path == SCORING_METRICS_PATH:
            return self.scoring_app, '/metrics'
        if SCORING_PATH.match(path):
            return self.scoring_app, path
        if INTAKE_PATH.match(path):
            return self.intake_app, path
        return self.catalog_app, path

    async def __call__(self, scope, receive, send) -> None:
        if scope['type'] == 'lifespan':
            await self._lifespan(scope, receive, send)
            return
        if self._owner is not None and not self._ready and scope['type'] == 'http':
            await JSONResponse({'reason_code': 'service_unavailable', 'message': 'Вузол не завершив запуск',
                                'request_id': uuid4().hex}, status_code=503)(scope, receive, send)
            return
        target, path = self.route(scope['path'])
        if path != scope['path']:
            scope = {**scope, 'path': path, 'raw_path': path.encode('ascii')}
        if scope['type'] != 'http':
            await target(scope, receive, send)
            return

        async def send_with_node(message) -> None:
            # Який вузол відповів: для діагностики балансування та e2e-перевірки обох вузлів.
            if message['type'] == 'http.response.start':
                message = {**message, 'headers': [*message.get('headers', []), self._ingress_header]}
            await send(message)

        await target(scope, receive, send_with_node)

    @contextlib.asynccontextmanager
    async def lifespan(self):
        async with contextlib.AsyncExitStack() as stack:
            if self._owner is not None:
                await stack.enter_async_context(self._owner.hold())
            for app in (self.catalog_app, self.intake_app, self.scoring_app):
                await stack.enter_async_context(app.router.lifespan_context(app))
            if self._owner is not None:
                await self._owner.reopen_before_serving(self.intake_app.state.ingress_tracker)
            stop_event = asyncio.Event()
            task = asyncio.create_task(self._ticker.run_forever(stop_event), name='lifecycle-ticker') if self._ticker else None
            try:
                self._ready = True
                yield
            finally:
                self._ready = False
                # Даємо поточній транзакції такту завершитися до закриття всіх запусків у lifespan intake.
                if task is not None:
                    stop_event.set()
                    await task

    async def _lifespan(self, scope, receive, send) -> None:
        message = await receive()
        assert message['type'] == 'lifespan.startup'
        manager = self.lifespan()
        try:
            await manager.__aenter__()
        except BaseException as exc:
            log.exception('Запуск вузла не вдався')
            await send({'type': 'lifespan.startup.failed', 'message': repr(exc)})
            return
        await send({'type': 'lifespan.startup.complete'})
        message = await receive()
        assert message['type'] == 'lifespan.shutdown'
        try:
            await manager.__aexit__(None, None, None)
        except BaseException as exc:
            await send({'type': 'lifespan.shutdown.failed', 'message': repr(exc)})
            return
        await send({'type': 'lifespan.shutdown.complete'})


def create_app(settings: Settings | None = None, start_ticker: bool = True) -> IntegratedApp:
    settings = settings or get_settings()
    if settings.deployment_profile != 'integrated':
        raise RuntimeError('competition_engine.integrated потребує DEPLOYMENT_PROFILE=integrated')

    score_ledger = ScoreLedger()
    progress_reader = score_ledger
    catalog = build_catalog(progress_reader=progress_reader)
    catalog_app = create_catalog_app(catalog)

    db = DatabaseManager(settings)
    owner = IngressOwnership(db, settings.ingress_id)
    intake_app = create_intake_app(
        settings=settings,
        db_manager=db,
        catalog_access=AsyncCatalogAccess(catalog.catalog_access),
        task_config_reader=AsyncTaskConfigReader(catalog.task_config_reader),
        module_registry=catalog.module_registry,
        session_resolver=CatalogSessionResolver(catalog.session_service),
        audit_writer=AsyncAuditWriter(),
        repo=IntegratedSubmissionRepository(owner),
        # Схему створює одноразовий сервіс migrate (integrated/migrate.py), а не кожен із двох вузлів.
        run_migrations_on_startup=False,
    )

    from competition_engine.scoring.runtime import app as scoring_app

    ticker = LifecycleTicker(intake_app.state.db, intake_app.state.ingress_tracker,
                             settings.ingress_id) if start_ticker else None
    return IntegratedApp(catalog_app, intake_app, scoring_app, ticker, settings.ingress_id, owner)
