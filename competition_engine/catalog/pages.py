"""HTML-сторінки каталогу (/ui). Звичайні форми без фонових запитів; F5 читає стан із сервера.

Форма перетворюється на ту саму команду сервісу, що й JSON API, з тією самою перевіркою CSRF.
"""
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.types import (
    AccessStatus, EntryRequest, EventCreate, EventEdit, EventState, ReasonCode, TaskTextEdit, TaskWrite, TrackInput,
)
from competition_engine.modules.ctf.module import DEFAULT_SCORING
from . import store
from .auth import CSRF_COOKIE, User
from .db import connect
from .zones import local_to_utc, to_local, utc_now

TEMPLATES = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / 'templates' / 'catalog')


def _local(moment: datetime | None, zone: str) -> str:
    return '' if moment is None else to_local(moment, zone).strftime('%d.%m.%Y %H:%M %Z')


def _utc(moment: datetime | None) -> str:
    return '' if moment is None else moment.astimezone(timezone.utc).strftime('%d.%m.%Y %H:%M:%S UTC')


def _input(moment: datetime | None, zone: str) -> str:
    """Значення для <input type=datetime-local> у поясі події."""
    return '' if moment is None else to_local(moment, zone).strftime('%Y-%m-%dT%H:%M')


def _size(value: int) -> str:
    for unit in ('Б', 'КБ', 'МБ', 'ГБ'):
        if value < 1024 or unit == 'ГБ':
            return f'{value:.0f} {unit}' if unit == 'Б' else f'{value:.1f} {unit}'
        value /= 1024
    return str(value)


TEMPLATES.env.filters.update(local=_local, utc=_utc, dtinput=_input, size=_size)


def render(request: Request, name: str, status: int = 200, **context) -> HTMLResponse:
    context.setdefault('user', getattr(request.state, 'user', None))
    context.setdefault('csrf', request.cookies.get(CSRF_COOKIE, ''))
    context.setdefault('now', utc_now())
    return TEMPLATES.TemplateResponse(request=request, name=name, context=context, status_code=status)


def render_error(request: Request, status: int, message: str) -> HTMLResponse:
    return render(request, 'error.html', status=status, message=message)


def _see_other(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _parse_local(value: str | None, zone: str) -> datetime | None:
    if not value:
        return None
    try:
        naive = datetime.fromisoformat(value)
    except ValueError as exc:
        raise DomainError(ReasonCode.INVALID_INPUT, f'Некоректна дата: {value}') from exc
    return local_to_utc(naive.replace(tzinfo=None), zone)


def _model(model, **fields):
    try:
        return model(**fields)
    except ValidationError as exc:
        details = '; '.join(f"{'.'.join(str(p) for p in e['loc']) or 'форма'}: {e['msg']}" for e in exc.errors()[:5])
        raise DomainError(ReasonCode.INVALID_INPUT, 'Перевірте поля форми: ' + details) from exc


def build_router(catalog, optional_user: Callable[[Request], User | None]) -> APIRouter:
    router = APIRouter()
    sessions = catalog.session_service

    def viewer(request: Request) -> User | None:
        request.state.user = optional_user(request)
        return request.state.user

    def require(request: Request) -> User:
        user = viewer(request)
        if user is None:
            raise DomainError(ReasonCode.UNAUTHENTICATED, 'Увійдіть, щоб продовжити.')
        return user

    async def form_of(request: Request, user: User) -> dict:
        form = await request.form()
        sessions.verify_csrf(user, form.get('csrf_token'))
        return form

    def owned(user: User, event_id: str) -> store.EventRow:
        with connect() as tx:
            return store.owned_event(tx, event_id, user.user_id)

    # --- каталог подій і вхід -------------------------------------------------------------------
    @router.get('')
    def event_list(request: Request):
        user = viewer(request)
        events = catalog.event_service.list_events(user.user_id if user else None).items
        return render(request, 'event_list.html', events=events)

    @router.post('/login')
    async def login(request: Request):
        form = await request.form()
        try:
            issued = sessions.authenticate(str(form.get('login', '')), str(form.get('password', '')))
        except DomainError as exc:
            return render_error(request, exc.status, exc.message)
        from .runtime import set_session_cookies
        response = _see_other('/ui')
        set_session_cookies(response, issued.session_token, issued.csrf_token)
        return response

    @router.post('/logout')
    async def logout(request: Request):
        user = require(request)
        await form_of(request, user)
        sessions.revoke_session(user.session_id)
        from .runtime import clear_session_cookies
        response = _see_other('/ui')
        clear_session_cookies(response)
        return response

    @router.post('/me/timezone')
    async def update_zone(request: Request):
        user = require(request)
        form = await form_of(request, user)
        sessions.update_timezone(user.user_id, str(form.get('timezone', '')))
        return _see_other(str(form.get('next') or '/ui'))

    # --- сторінка змагання ----------------------------------------------------------------------
    def event_page(request: Request, user: User | None, event_id: str, invite_code: str | None = None,
                   status: int = 200):
        event = catalog.event_service.get_event(event_id, user.user_id if user else None)
        entry = cards = tracks = None
        is_owner = False
        if user is not None:
            with connect() as tx:
                is_owner = store.find_event(tx, event_id).owner_id == user.user_id
            entry = catalog.entry_service.my_entry(event_id, user.user_id)
            if entry is not None or is_owner:
                cards = catalog.task_catalog.list_tasks(event_id, user.user_id, utc_now()).items
                tracks = catalog.task_catalog.list_tracks(event_id, user.user_id)
        with connect() as tx:
            track_of = {t.task_id: t.track_id for t in store.list_tasks(tx, event_id)}
        titles = {c.task_id: c.title for c in cards or []}
        return render(request, 'event_detail.html', status=status, event=event, entry=entry, cards=cards,
                      tracks=tracks, track_of=track_of, titles=titles, is_owner=is_owner, invite_code=invite_code,
                      registration_open=event.state == EventState.SCHEDULED, AccessStatus=AccessStatus)

    @router.get('/events/{event_id}')
    def event_detail(request: Request, event_id: str):
        return event_page(request, viewer(request), event_id)

    @router.post('/events/{event_id}/entry')
    async def register(request: Request, event_id: str):
        user = require(request)
        form = await form_of(request, user)
        data = _model(EntryRequest, action=form.get('action'), display_name=form.get('display_name') or None,
                      invite_code=form.get('invite_code') or None)
        result = catalog.entry_service.register_entry(event_id, user.user_id, data)
        return event_page(request, user, event_id, invite_code=result.invite_code, status=201)

    @router.post('/events/{event_id}/leave')
    async def leave(request: Request, event_id: str):
        user = require(request)
        await form_of(request, user)
        catalog.entry_service.leave_entry(event_id, user.user_id)
        return _see_other(f'/ui/events/{event_id}')

    # --- сторінка завдання ----------------------------------------------------------------------
    @router.get('/tasks/{task_id}')
    def task_detail(request: Request, task_id: str):
        user = require(request)
        detail = catalog.task_catalog.get_task(task_id, user.user_id, utc_now())
        event = catalog.event_service.get_event(detail.card.event_id, user.user_id)
        admin = attachments = None
        try:
            admin = catalog.task_catalog.preview_task(task_id, user.user_id)
            attachments = catalog.attachment_service.list_attachments(task_id, user.user_id)
        except DomainError:
            pass  # не власник — звичайна сторінка учасника
        prerequisite = None
        if detail.card.prerequisite_task_id:
            with connect() as tx:
                row = store.find_task(tx, detail.card.prerequisite_task_id)
                prerequisite = row.title if row else detail.card.prerequisite_task_id
        return render(request, 'task_detail.html', detail=detail, event=event, admin=admin,
                      owner_attachments=attachments, prerequisite=prerequisite, AccessStatus=AccessStatus)

    @router.post('/tasks/{task_id}/attachments/{attachment_id}/download')
    async def download(request: Request, task_id: str, attachment_id: str):
        user = require(request)
        await form_of(request, user)
        link = catalog.attachment_service.issue_link(task_id, attachment_id, user.user_id, utc_now())
        return _see_other(link.download_url)

    # --- панель організатора --------------------------------------------------------------------
    @router.get('/organizer')
    def organizer_dashboard(request: Request):
        user = require(request)
        if not user.is_organizer:
            raise DomainError(ReasonCode.FORBIDDEN, 'Панель доступна організаторам.')
        with connect() as tx:
            rows = tx.execute('''SELECT e.event_id,
                                        (SELECT count(*) FROM tasks t WHERE t.event_id=e.event_id),
                                        (SELECT count(*) FROM entries n WHERE n.event_id=e.event_id),
                                        (SELECT max(occurred_at) FROM audit_records a WHERE a.event_id=e.event_id)
                                 FROM events e WHERE e.owner_id=%s''', (user.user_id,)).fetchall()
        stats = {r[0]: r[1:] for r in rows}
        events = [e for e in catalog.event_service.list_events(user.user_id).items if e.event_id in stats]
        return render(request, 'organizer_dashboard.html', events=events, stats=stats,
                      modules=catalog.module_registry.list_modules().items)

    def event_form_page(request: Request, user: User, event_id: str | None, status: int = 200, **extra):
        event = tasks = tracks = None
        attachments: dict = {}
        if event_id is not None:
            owned(user, event_id)
            event = catalog.event_service.get_event(event_id, user.user_id)
            tracks = catalog.task_catalog.list_tracks(event_id, user.user_id)
            with connect() as tx:
                tasks = store.list_tasks(tx, event_id)
            attachments = {t.task_id: catalog.attachment_service.list_attachments(t.task_id, user.user_id)
                           for t in tasks}
        return render(request, 'event_form.html', status=status, event=event, tracks=tracks, tasks=tasks,
                      attachments=attachments, modules=catalog.module_registry.list_modules().items,
                      scoring=DEFAULT_SCORING, zone=(event.timezone if event else user.timezone), **extra)

    @router.get('/organizer/events/new')
    def new_event(request: Request):
        user = require(request)
        if not user.is_organizer:
            raise DomainError(ReasonCode.FORBIDDEN, 'Створювати події може лише організатор.')
        return event_form_page(request, user, None)

    @router.post('/organizer/events')
    async def create_event(request: Request):
        user = require(request)
        form = await form_of(request, user)
        zone = str(form.get('timezone') or 'UTC')
        data = _model(EventCreate, title=form.get('title'), description=form.get('description') or '',
                      timezone=zone, start_at=_parse_local(form.get('start_at'), zone),
                      end_at=_parse_local(form.get('end_at'), zone), mode=form.get('mode'),
                      module_key=form.get('module_key'))
        event = catalog.event_service.create_event(user.user_id, data)
        return _see_other(f'/ui/organizer/events/{event.event_id}')

    @router.get('/organizer/events/{event_id}')
    def edit_event(request: Request, event_id: str):
        return event_form_page(request, require(request), event_id)

    @router.post('/organizer/events/{event_id}')
    async def update_event(request: Request, event_id: str):
        user = require(request)
        form = await form_of(request, user)
        event = owned(user, event_id)
        fields = {'title': form.get('title'), 'description': form.get('description') or ''}
        if not event.published:
            zone = str(form.get('timezone') or event.timezone)
            fields.update(timezone=zone, start_at=_parse_local(form.get('start_at'), zone),
                          end_at=_parse_local(form.get('end_at'), zone), mode=form.get('mode'),
                          module_key=form.get('module_key'))
        catalog.event_service.update_event(event_id, user.user_id, _model(EventEdit, **fields))
        return _see_other(f'/ui/organizer/events/{event_id}')

    @router.post('/organizer/events/{event_id}/tracks')
    async def create_track(request: Request, event_id: str):
        user = require(request)
        form = await form_of(request, user)
        catalog.task_catalog.create_track(event_id, user.user_id, _model(TrackInput, title=form.get('title')))
        return _see_other(f'/ui/organizer/events/{event_id}')

    @router.post('/organizer/events/{event_id}/tasks')
    async def save_task(request: Request, event_id: str):
        user = require(request)
        form = await form_of(request, user)
        event = owned(user, event_id)
        rule = form.get('unlock_rule')
        data = _model(TaskWrite, track_id=form.get('track_id'), title=form.get('title'),
                      statement=form.get('statement') or '', checker_type=form.get('checker_type'),
                      checker_version=form.get('checker_version'),
                      checker_config={'expected_answer': form.get('expected_answer') or ''},
                      scoring_config=DEFAULT_SCORING, unlock_rule=rule,
                      opens_at=_parse_local(form.get('opens_at'), event.timezone) if rule == 'at_time' else None,
                      prerequisite_task_id=(form.get('prerequisite_task_id') or None) if rule == 'after_solve' else None)
        task_id = form.get('task_id') or None
        catalog.task_catalog.save_task(event_id, user.user_id, data, task_id)
        return _see_other(f'/ui/organizer/events/{event_id}')

    @router.post('/organizer/tasks/{task_id}/text')
    async def edit_task_text(request: Request, task_id: str):
        user = require(request)
        form = await form_of(request, user)
        task = catalog.task_catalog.edit_task_text(task_id, user.user_id, _model(
            TaskTextEdit, title=form.get('title'), statement=form.get('statement') or ''))
        return _see_other(f'/ui/organizer/events/{task.event_id}')

    @router.post('/organizer/tasks/{task_id}/attachments')
    async def upload(request: Request, task_id: str):
        user = require(request)
        form = await form_of(request, user)
        file = form.get('file')
        if not isinstance(file, UploadFile) or not file.filename:
            raise DomainError(ReasonCode.INVALID_INPUT, 'Оберіть файл.')
        catalog.attachment_service.store_attachment(task_id, user.user_id, file)
        return _see_other(f'/ui/organizer/events/{catalog.task_catalog.preview_task(task_id, user.user_id).event_id}')

    @router.post('/organizer/events/{event_id}/publish')
    async def publish(request: Request, event_id: str):
        user = require(request)
        await form_of(request, user)
        try:
            catalog.event_service.publish_event(event_id, user.user_id)
        except DomainError as exc:
            if exc.reason_code in (ReasonCode.INVALID_INPUT, ReasonCode.INVALID_PREREQUISITE,
                                   ReasonCode.INVALID_TRANSITION):
                return event_form_page(request, user, event_id, status=exc.status, publish_error=exc.message)
            raise
        return _see_other(f'/ui/organizer/events/{event_id}')

    return router
