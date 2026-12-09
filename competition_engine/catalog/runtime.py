"""Точка складання профілю catalog: сервіси, JSON API з contracts/openapi.json і HTML-сторінки.

Запуск: uvicorn --factory competition_engine.catalog.runtime:create_app
"""
import logging
import os
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, Path as PathParam, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from psycopg import OperationalError

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.ports import ProgressPort
from competition_engine.contracts.types import (
    AttachmentLink, AttachmentView, EntryRegistration, EntryRequest, ErrorResponse, EventCreate, EventEdit,
    EventView, Events, HealthView, LoginRequest, Modules, ReasonCode, SessionView, TaskAdminView, TaskCards,
    TaskDetail, TaskTextEdit, TaskWrite, TrackInput, TrackView, ZoneUpdate,
)
from competition_engine.modules.ctf.module import CtfModule
from competition_engine.ui import mount_ui_assets
from .access import CatalogAccessService, TaskConfigReader
from .audit import AuditWriter
from .auth import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE, SESSION_TTL, SessionService, User
from .context import current_request_id, set_request_id
from .db import connect
from .entries import EntryService
from .events import EventService
from .files import AttachmentService, ObjectStore, S3ObjectStore
from .modules import ModuleRegistry
from .tasks import TaskCatalog
from .zones import utc_now

log = logging.getLogger('competition.catalog')
ID = Annotated[str, PathParam(min_length=1, max_length=128)]
CSRF = Annotated[str | None, Header(alias=CSRF_HEADER, max_length=128)]


@dataclass
class Catalog:
    """Іменовані об’єкти точки складання (словник §2, §6)."""
    session_service: SessionService
    event_service: EventService
    entry_service: EntryService
    task_catalog: TaskCatalog
    catalog_access: CatalogAccessService
    attachment_service: AttachmentService
    audit_writer: AuditWriter
    module_registry: ModuleRegistry
    task_config_reader: TaskConfigReader
    progress_reader: ProgressPort


def build_progress_reader(profile: str) -> ProgressPort:
    if profile == 'catalog':
        from tests.catalog_doubles import FixtureProgressReader  # синхронний порт каталогу
        return FixtureProgressReader.from_examples()
    if profile == 'integrated':
        from competition_engine.scoring.ledger import ScoreLedger
        return ScoreLedger()
    raise RuntimeError(f'DEPLOYMENT_PROFILE={profile!r}: каталог працює в профілях catalog або integrated')


def build_catalog(progress_reader: ProgressPort | None = None, object_store: ObjectStore | None = None,
                  session_secret: bytes | None = None) -> Catalog:
    progress_reader = progress_reader or build_progress_reader(os.getenv('DEPLOYMENT_PROFILE', 'catalog'))
    audit_writer = AuditWriter()
    module_registry = ModuleRegistry([CtfModule()])
    return Catalog(
        session_service=SessionService(session_secret),
        event_service=EventService(module_registry, audit_writer),
        entry_service=EntryService(audit_writer),
        task_catalog=TaskCatalog(progress_reader, module_registry, audit_writer),
        catalog_access=CatalogAccessService(progress_reader),
        attachment_service=AttachmentService(object_store or S3ObjectStore(), progress_reader, audit_writer),
        audit_writer=audit_writer, module_registry=module_registry, task_config_reader=TaskConfigReader(),
        progress_reader=progress_reader)


def error_response(status: int, reason: ReasonCode, message: str) -> JSONResponse:
    body = ErrorResponse(reason_code=reason, message=message, request_id=current_request_id())
    return JSONResponse(status_code=status, content=body.model_dump(mode='json'))


def set_session_cookies(response: Response, session_token: str, csrf_token: str) -> None:
    secure = os.getenv('COOKIE_SECURE', '0') == '1'
    age = int(SESSION_TTL.total_seconds())
    response.set_cookie(SESSION_COOKIE, session_token, max_age=age, httponly=True, samesite='lax', secure=secure,
                        path='/')
    # CSRF-cookie читає сторінка або клієнт і повертає в X-CSRF-Token (подвійна перевірка з дайджестом у БД).
    response.set_cookie(CSRF_COOKIE, csrf_token, max_age=age, httponly=False, samesite='strict', secure=secure,
                        path='/')


def clear_session_cookies(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path='/')
    response.delete_cookie(CSRF_COOKIE, path='/')


def create_app(catalog: Catalog | None = None) -> FastAPI:
    catalog = catalog or build_catalog()
    app = FastAPI(title='Каталог і доступ')
    mount_ui_assets(app)
    app.state.catalog = catalog
    sessions = catalog.session_service

    @app.middleware('http')
    async def request_id(request: Request, call_next):
        set_request_id(request.headers.get('X-Request-ID'))
        response = await call_next(request)
        response.headers['X-Request-ID'] = current_request_id()
        return response

    def is_ui(request: Request) -> bool:
        return request.url.path == '/ui' or request.url.path.startswith('/ui/')

    @app.exception_handler(DomainError)
    async def domain_error(request: Request, exc: DomainError):
        if is_ui(request):
            from .pages import render_error
            return render_error(request, exc.status, exc.message)
        return error_response(exc.status, exc.reason_code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        details = '; '.join(f"{'.'.join(str(p) for p in e['loc'][1:]) or e['loc'][0]}: {e['msg']}"
                            for e in exc.errors()[:5])
        if is_ui(request):
            from .pages import render_error
            return render_error(request, 422, 'Перевірте поля форми: ' + details)
        return error_response(422, ReasonCode.INVALID_INPUT, 'Некоректні дані: ' + details)

    @app.exception_handler(OperationalError)
    async def unavailable(request: Request, exc: OperationalError):
        log.warning('БД недоступна: %s', exc)
        return error_response(503, ReasonCode.SERVICE_UNAVAILABLE, 'База даних тимчасово недоступна.')

    def optional_user(request: Request) -> User | None:
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return None
        try:
            return sessions.resolve_user(token)
        except DomainError:
            return None

    def current_user(request: Request) -> User:
        return sessions.resolve_user(request.cookies.get(SESSION_COOKIE, ''))

    def csrf_user(request: Request, x_csrf_token: CSRF = None) -> User:
        user = current_user(request)
        sessions.verify_csrf(user, x_csrf_token)
        return user

    def organizer(user: Annotated[User, Depends(current_user)]) -> User:
        if not user.is_organizer:
            raise DomainError(ReasonCode.FORBIDDEN, 'Потрібна роль організатора.')
        return user

    def csrf_organizer(user: Annotated[User, Depends(csrf_user)]) -> User:
        return organizer(user)

    Viewer = Annotated[User | None, Depends(optional_user)]
    Authed = Annotated[User, Depends(current_user)]
    Mutating = Annotated[User, Depends(csrf_user)]
    Organizer = Annotated[User, Depends(organizer)]
    MutatingOrganizer = Annotated[User, Depends(csrf_organizer)]

    api = APIRouter(tags=['catalog'])

    # --- сесії ----------------------------------------------------------------------------------
    @api.post('/sessions', status_code=201, response_model=SessionView, operation_id='create_session')
    def create_session(data: LoginRequest, response: Response):
        issued = sessions.authenticate(data.login, data.password)
        set_session_cookies(response, issued.session_token, issued.csrf_token)
        return SessionView(**issued.model_dump())

    @api.delete('/sessions/current', status_code=204, operation_id='delete_session')
    def delete_session(user: Mutating):
        sessions.revoke_session(user.session_id)
        response = Response(status_code=204)
        clear_session_cookies(response)
        return response

    @api.patch('/me', response_model=SessionView, operation_id='update_timezone')
    def update_timezone(data: ZoneUpdate, user: Mutating):
        return sessions.update_timezone(user.user_id, data.timezone)

    # --- модулі й події -------------------------------------------------------------------------
    @api.get('/modules', response_model=Modules, operation_id='list_modules')
    def list_modules(user: Organizer):
        return catalog.module_registry.list_modules()

    @api.get('/events', response_model=Events, operation_id='list_events')
    def list_events(user: Viewer):
        return catalog.event_service.list_events(user.user_id if user else None)

    @api.post('/events', status_code=201, response_model=EventView, operation_id='create_event')
    def create_event(data: EventCreate, user: MutatingOrganizer):
        return catalog.event_service.create_event(user.user_id, data)

    @api.get('/events/{event_id}', response_model=EventView, operation_id='get_event')
    def get_event(event_id: ID, user: Viewer):
        return catalog.event_service.get_event(event_id, user.user_id if user else None)

    @api.patch('/events/{event_id}', response_model=EventView, operation_id='update_event')
    def update_event(event_id: ID, data: EventEdit, user: Mutating):
        return catalog.event_service.update_event(event_id, user.user_id, data)

    @api.post('/events/{event_id}/publish', response_model=EventView, operation_id='publish_event')
    def publish_event(event_id: ID, user: Mutating):
        return catalog.event_service.publish_event(event_id, user.user_id)

    @api.post('/events/{event_id}/tracks', status_code=201, response_model=TrackView, operation_id='create_track')
    def create_track(event_id: ID, data: TrackInput, user: Mutating):
        return catalog.task_catalog.create_track(event_id, user.user_id, data)

    # --- завдання -------------------------------------------------------------------------------
    @api.post('/events/{event_id}/tasks', status_code=201, response_model=TaskAdminView, operation_id='create_task')
    def create_task(event_id: ID, data: TaskWrite, user: Mutating):
        return catalog.task_catalog.save_task(event_id, user.user_id, data)

    @api.get('/events/{event_id}/tasks', response_model=TaskCards, operation_id='list_tasks')
    def list_tasks(event_id: ID, user: Authed):
        return catalog.task_catalog.list_tasks(event_id, user.user_id, utc_now())

    @api.put('/tasks/{task_id}', response_model=TaskAdminView, operation_id='replace_draft_task')
    def replace_draft_task(task_id: ID, data: TaskWrite, user: Mutating):
        return catalog.task_catalog.replace_draft_task(task_id, user.user_id, data)

    @api.patch('/tasks/{task_id}', response_model=TaskAdminView, operation_id='edit_task_text')
    def edit_task_text(task_id: ID, data: TaskTextEdit, user: Mutating):
        return catalog.task_catalog.edit_task_text(task_id, user.user_id, data)

    @api.get('/tasks/{task_id}', response_model=TaskDetail, response_model_exclude_none=True,
             operation_id='get_task')
    def get_task(task_id: ID, user: Authed):
        return catalog.task_catalog.get_task(task_id, user.user_id, utc_now())

    @api.get('/tasks/{task_id}/preview', response_model=TaskAdminView, operation_id='preview_task')
    def preview_task(task_id: ID, user: Authed):
        return catalog.task_catalog.preview_task(task_id, user.user_id)

    # --- участь ---------------------------------------------------------------------------------
    @api.post('/events/{event_id}/entries', status_code=201, response_model=EntryRegistration,
              response_model_exclude_none=True, operation_id='register_entry')
    def register_entry(event_id: ID, data: EntryRequest, user: Mutating):
        return catalog.entry_service.register_entry(event_id, user.user_id, data)

    @api.delete('/events/{event_id}/entries/me', status_code=204, operation_id='leave_entry')
    def leave_entry(event_id: ID, user: Mutating):
        catalog.entry_service.leave_entry(event_id, user.user_id)
        return Response(status_code=204)

    # --- файли ----------------------------------------------------------------------------------
    @api.post('/tasks/{task_id}/attachments', status_code=201, response_model=AttachmentView,
              operation_id='upload_attachment')
    def upload_attachment(task_id: ID, file: UploadFile, user: Mutating):
        return catalog.attachment_service.store_attachment(task_id, user.user_id, file)

    @api.post('/tasks/{task_id}/attachments/{attachment_id}/link', response_model=AttachmentLink,
              operation_id='issue_attachment_link')
    def issue_attachment_link(task_id: ID, attachment_id: ID, user: Mutating):
        return catalog.attachment_service.issue_link(task_id, attachment_id, user.user_id, utc_now())

    # --- стан процесу ---------------------------------------------------------------------------
    @api.get('/health/live', response_model=HealthView, operation_id='get_liveness', tags=['probe'])
    def get_liveness():
        return HealthView(status='ok')

    @api.get('/health/ready', response_model=HealthView, operation_id='get_readiness', tags=['probe'])
    def get_readiness():
        with connect() as tx:
            tx.execute('SELECT 1')
        return HealthView(status='ok')

    app.include_router(api)

    from .pages import build_router
    app.include_router(build_router(catalog, optional_user), prefix='/ui', include_in_schema=False)

    @app.get('/', include_in_schema=False)
    def root():
        return RedirectResponse('/ui', status_code=303)

    return app
