from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Protocol

from fastapi import APIRouter, Depends, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from competition_engine.ui import mount_ui_assets, ui_templates
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from competition_engine.config import Settings, get_settings
from competition_engine.contracts.enums import AccountRole, ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.contracts.models import (
    ErrorResponse,
    EventMonitor,
    HealthView,
    MySubmissions,
    SessionView,
    SubmissionCreate,
    SubmissionReceipt,
    SubmissionView,
)
from competition_engine.contracts.async_ports import (
    AuditWriterPort,
    CatalogAccessPort,
    TaskConfigReader,
)
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.ingress import IngressTracker, ReceiptClockMiddleware
from competition_engine.intake.metrics import (
    OLDEST_PENDING_SECONDS,
    PENDING_SUBMISSIONS,
    RECEIPT_SECONDS,
    SUBMISSION_RETRIES_TOTAL,
    SUBMISSIONS_RECEIVED_TOTAL,
    TECHNICAL_ERRORS_TOTAL,
)
from competition_engine.intake.repository import SubmissionRepository
from competition_engine.intake.submissions import SubmissionService
from competition_engine.modules.ctf.checker import ExactFlagChecker
from competition_engine.modules.ctf.module import CtfModule


class SessionResolverPort(Protocol):
    async def resolve_session(self, request: Request) -> SessionView:
        ...


class FixtureSessionResolver:
    """
    Автономний резолвер сесії для профілю intake та навантажувальних тестів k6.
    Приймає заголовок X-User-Id (та опціонально X-User-Role) або cookie competition_session.
    """

    def __init__(self, default_timezone: str = "Europe/Kyiv") -> None:
        self._default_timezone = default_timezone

    async def resolve_session(self, request: Request) -> SessionView:
        user_id = request.headers.get("X-User-Id")
        role_raw = request.headers.get("X-User-Role")

        if not user_id:
            cookie_val = request.cookies.get("competition_session")
            if cookie_val:
                parts = cookie_val.split(":", 1)
                user_id = parts[0]
                if len(parts) == 2 and not role_raw:
                    role_raw = parts[1]

        if not user_id or not user_id.strip():
            raise CompetitionError(
                ReasonCode.UNAUTHENTICATED,
                "Authentication required (provide X-User-Id header or competition_session cookie)",
            )

        role = AccountRole.PARTICIPANT
        if role_raw == AccountRole.ORGANIZER.value or user_id.startswith("ORG"):
            role = AccountRole.ORGANIZER

        return SessionView(
            user_id=user_id.strip(),
            public_name=f"User {user_id.strip()}",
            role=role,
            timezone=self._default_timezone,
        )


def create_intake_app(
    settings: Settings | None = None,
    db_manager: DatabaseManager | None = None,
    catalog_access: CatalogAccessPort | None = None,
    task_config_reader: TaskConfigReader | None = None,
    session_resolver: SessionResolverPort | None = None,
    audit_writer: AuditWriterPort | None = None,
    run_migrations_on_startup: bool = True,
    repo: SubmissionRepository | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    db = db_manager or DatabaseManager(settings=cfg)
    repo = repo or SubmissionRepository()
    tracker = IngressTracker(db_manager=db, repo=repo)

    ports_missing = None in (catalog_access, task_config_reader, audit_writer, session_resolver)
    if cfg.deployment_profile == "integrated" and ports_missing:
        # Справжні порти каталогу (частина 1) замість тестових двійників і X-User-Id.
        from competition_engine.catalog.intake_bridge import build_intake_ports

        ports = build_intake_ports()
        catalog_access = catalog_access or ports.catalog_access
        task_config_reader = task_config_reader or ports.task_config_reader
        audit_writer = audit_writer or ports.audit_writer
        session_resolver = session_resolver or ports.session_resolver

    if catalog_access is None or task_config_reader is None or audit_writer is None:
        from tests.doubles import (
            FixtureCatalogAccess,
            FixtureProgressReader,
            FixtureTaskConfigReader,
            InMemoryAuditWriter,
            load_fixture_data,
        )

        fixture = load_fixture_data()
        progress = FixtureProgressReader()
        if catalog_access is None:
            catalog_access = FixtureCatalogAccess(fixture=fixture, progress_reader=progress)
        if task_config_reader is None:
            task_config_reader = FixtureTaskConfigReader(
                fixture=fixture,
                hmac_key=cfg.flag_hmac_key,
                key_version=cfg.flag_hmac_key_version,
            )
        if audit_writer is None:
            audit_writer = InMemoryAuditWriter()

    checker = ExactFlagChecker(settings=cfg)
    module = CtfModule(checker=checker)

    service = SubmissionService(
        db_manager=db,
        catalog_access=catalog_access,
        task_config_reader=task_config_reader,
        repo=repo,
        module=module,
        ingress_tracker=tracker,
        audit_writer=audit_writer,
        settings=cfg,
    )

    resolver = session_resolver or FixtureSessionResolver()
    templates = ui_templates('intake')

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if run_migrations_on_startup:
            await db.apply_migrations("db/migrations/intake")
        try:
            yield
            await tracker.shutdown()
        finally:
            await db.dispose()

    app = FastAPI(
        title="Competition Engine — Intake API",
        version="0.2.1",
        lifespan=lifespan,
    )
    mount_ui_assets(app)
    app.state.db = db
    app.state.submission_service = service
    app.state.ingress_tracker = tracker
    app.state.settings = cfg

    @app.middleware("http")
    async def identify_request(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers.setdefault("X-Request-ID", request_id)
        return response

    @app.exception_handler(CompetitionError)
    async def competition_error_handler(request: Request, exc: CompetitionError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "unknown")
        if exc.status_code >= 500:
            TECHNICAL_ERRORS_TOTAL.labels(
                ingress_id=cfg.ingress_id,
                reason_code=exc.reason_code.value,
            ).inc()
        body = ErrorResponse(
            reason_code=exc.reason_code,
            message=exc.message,
            request_id=request_id,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=body.model_dump(mode="json"),
            headers={"X-Request-ID": request_id},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "unknown")
        body = ErrorResponse(
            reason_code=ReasonCode.INVALID_INPUT,
            message=str(exc.errors()),
            request_id=request_id,
        )
        return JSONResponse(
            status_code=422,
            content=body.model_dump(mode="json"),
            headers={"X-Request-ID": request_id},
        )

    async def get_current_user(request: Request) -> SessionView:
        return await resolver.resolve_session(request)

    async def require_organizer(user: SessionView = Depends(get_current_user)) -> SessionView:
        if user.role != AccountRole.ORGANIZER:
            raise CompetitionError(
                ReasonCode.FORBIDDEN,
                "Organizer role required for this operation",
            )
        return user

    # --- Ендпоінти приймання (Розділ 9 специфікації) ---

    timed_submissions = APIRouter(route_class=ReceiptClockMiddleware)

    @timed_submissions.post(
        "/tasks/{task_id}/submissions",
        operation_id="submit_answer",
        response_model=SubmissionReceipt,
        status_code=202,
    )
    async def submit_answer(
        task_id: str,
        payload: SubmissionCreate,
        request: Request,
        response: Response,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        user: SessionView = Depends(get_current_user),
    ) -> SubmissionReceipt:
        start_perf = time.perf_counter()

        outcome = "error"
        try:
            receipt, created = await service.accept_submission_with_outcome(
                task_id=task_id,
                author_id=user.user_id,
                answer=payload.answer,
                idempotency_key=idempotency_key or "",
                received_at=request.state.received_at,
                ingress_id=cfg.ingress_id,
            )
            if created:
                response.status_code = 202
                outcome = "created"
                SUBMISSIONS_RECEIVED_TOTAL.labels(ingress_id=cfg.ingress_id).inc()
            else:
                response.status_code = 200
                outcome = "retry"
                SUBMISSION_RETRIES_TOTAL.labels(ingress_id=cfg.ingress_id).inc()
            return receipt
        finally:
            elapsed = time.perf_counter() - start_perf
            RECEIPT_SECONDS.labels(ingress_id=cfg.ingress_id, outcome=outcome).observe(elapsed)

    app.include_router(timed_submissions)

    @app.get(
        "/submissions/{submission_id}",
        operation_id="get_submission",
        response_model=SubmissionView,
        status_code=200,
    )
    async def get_submission(
        submission_id: str,
        user: SessionView = Depends(get_current_user),
    ) -> SubmissionView:
        return await service.get_submission(
            submission_id=submission_id,
            viewer_id=user.user_id,
        )

    @app.get(
        "/events/{event_id}/submissions/me",
        operation_id="list_my_submissions",
        response_model=MySubmissions,
        status_code=200,
    )
    async def list_my_submissions(
        event_id: str,
        task_id: str = "T1",
        user: SessionView = Depends(get_current_user),
    ) -> MySubmissions:
        return await service.list_my_submissions(
            event_id=event_id,
            viewer_id=user.user_id,
            reference_task_id=task_id,
        )

    @app.get(
        "/events/{event_id}/submissions/history",
        response_class=HTMLResponse,
        status_code=200,
    )
    async def render_submission_history_page(
        event_id: str,
        request: Request,
        task_id: str = "T1",
    ) -> HTMLResponse:
        integrated = cfg.deployment_profile == "integrated"
        context = {"integrated": integrated, "event_id": event_id, "task_id": task_id}
        status = 200
        try:
            user = await get_current_user(request)
            context["viewer"] = user
            my_subs = await service.list_my_submissions(
                event_id=event_id, viewer_id=user.user_id, reference_task_id=task_id,
            )
            context["items"] = my_subs.items
        except CompetitionError as exc:
            status = exc.status_code
            context["error"] = {
                ReasonCode.UNAUTHENTICATED: ("Увійдіть у каталог, щоб прочитати історію." if integrated
                                             else "Для перегляду історії потрібна сесія учасника."),
                ReasonCode.FORBIDDEN: "Історія доступна лише учасникам цього змагання.",
                ReasonCode.NOT_FOUND: "Подію або завдання не знайдено.",
            }.get(exc.reason_code, "Не вдалося прочитати історію. Спробуйте оновити сторінку.")
        return templates.TemplateResponse(
            request=request, name="submission_history.html", context=context, status_code=status,
            headers={"Cache-Control": "no-store"},
        )

    @app.post(
        "/submissions/{submission_id}/requeue",
        operation_id="requeue_submission",
        response_model=SubmissionView,
        status_code=202,
    )
    async def requeue_submission(
        submission_id: str,
        request: Request,
        organizer: SessionView = Depends(require_organizer),
    ) -> SubmissionView:
        request_id = getattr(request.state, "request_id", "unknown")
        return await service.requeue_submission(
            submission_id=submission_id,
            owner_id=organizer.user_id,
            request_id=request_id,
        )

    async def read_event_monitor(event_id: str, owner_id: str) -> EventMonitor:
        monitor = await service.get_event_monitor(event_id=event_id, owner_id=owner_id)
        PENDING_SUBMISSIONS.labels(event_id=event_id).set(monitor.pending_count)
        age = 0.0
        if monitor.oldest_pending_at is not None:
            age = max(0.0, (datetime.now(timezone.utc) - monitor.oldest_pending_at).total_seconds())
        OLDEST_PENDING_SECONDS.labels(event_id=event_id).set(age)
        return monitor

    @app.get(
        "/events/{event_id}/monitor",
        operation_id="get_event_monitor",
        response_model=EventMonitor,
        status_code=200,
    )
    async def get_event_monitor(
        event_id: str,
        organizer: SessionView = Depends(require_organizer),
    ) -> EventMonitor:
        return await read_event_monitor(event_id, organizer.user_id)

    @app.get("/events/{event_id}/monitor/view", response_class=HTMLResponse, include_in_schema=False)
    async def render_event_monitor_page(event_id: str, request: Request) -> HTMLResponse:
        integrated = cfg.deployment_profile == "integrated"
        context = {"integrated": integrated, "event_id": event_id}
        status = 200
        try:
            viewer = await get_current_user(request)
            context["viewer"] = viewer
            organizer = await require_organizer(viewer)
            context["monitor"] = await read_event_monitor(event_id, organizer.user_id)
        except CompetitionError as exc:
            status = exc.status_code
            context["error"] = {
                ReasonCode.UNAUTHENTICATED: ("Увійдіть у каталог як організатор, щоб відкрити монітор." if integrated
                                             else "Для перегляду монітора потрібна сесія організатора."),
                ReasonCode.FORBIDDEN: "Монітор доступний лише організатору цієї події.",
                ReasonCode.NOT_FOUND: "Подію не знайдено.",
            }.get(exc.reason_code, "Не вдалося прочитати стан черги. Спробуйте оновити сторінку.")
        return templates.TemplateResponse(
            request=request, name="event_monitor.html", context=context, status_code=status,
            headers={"Cache-Control": "no-store"},
        )

    @app.get(
        "/health/live",
        operation_id="get_liveness",
        response_model=HealthView,
        status_code=200,
    )
    async def get_liveness() -> HealthView:
        return HealthView(status="ok")

    @app.get(
        "/health/ready",
        operation_id="get_readiness",
        response_model=HealthView,
        status_code=200,
    )
    async def get_readiness() -> HealthView:
        is_db_ok = await db.check_connectivity()
        if not is_db_ok:
            raise CompetitionError(
                ReasonCode.SERVICE_UNAVAILABLE,
                "PostgreSQL database is unreachable",
            )
        return HealthView(status="ready")

    @app.get("/metrics")
    async def prometheus_metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


app = create_intake_app()