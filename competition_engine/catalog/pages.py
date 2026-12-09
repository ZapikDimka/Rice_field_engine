"""HTML-сторінки каталогу (/ui). Звичайні форми без фонових запитів; F5 читає стан із сервера.

Форма перетворюється на ту саму команду сервісу, що й JSON API, з тією самою перевіркою CSRF.
"""
import os
from datetime import datetime
from typing import Callable
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.types import (
    AccessStatus, EntryRequest, EventCreate, EventEdit, EventState, ReasonCode, ScoringConfig,
    TaskTextEdit, TaskWrite, TrackInput,
)
from competition_engine.modules.ctf.module import DEFAULT_SCORING
from competition_engine.ui import ui_templates
from . import store
from .auth import CSRF_COOKIE, User
from .db import connect
from .zones import local_to_utc, to_local, utc_now

TEMPLATES = ui_templates('catalog')


def _input(moment: datetime | None, zone: str) -> str:
    """Значення для <input type=datetime-local> у поясі події."""
    if moment is None:
        return ''
    local = to_local(moment, zone).replace(tzinfo=None)
    return local.isoformat(timespec='milliseconds' if local.microsecond else 'seconds' if local.second else 'minutes')


def _input_fold(moment: datetime | None, zone: str) -> int | None:
    if moment is not None:
        local = to_local(moment, zone)
        if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
            return local.fold
    return None


def _size(value: int) -> str:
    for unit in ('Б', 'КБ', 'МБ', 'ГБ'):
        if value < 1024 or unit == 'ГБ':
            return f'{value:.0f} {unit}' if unit == 'Б' else f'{value:.1f} {unit}'
        value /= 1024
    return str(value)


TEMPLATES.env.filters.update(dtinput=_input, dtfold=_input_fold, size=_size, in_zone=to_local)


def render(request: Request, name: str, status: int = 200, **context) -> HTMLResponse:
    context.setdefault('user', getattr(request.state, 'user', None))
    context.setdefault('csrf', request.cookies.get(CSRF_COOKIE, ''))
    context.setdefault('now', utc_now())
    return TEMPLATES.TemplateResponse(request=request, name=name, context=context, status_code=status)


def render_error(request: Request, status: int, message: str) -> HTMLResponse:
    return render(request, 'error.html', status=status, message=message)


def _see_other(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _parse_local(form: FormData, field: str, zone: str, previous: datetime | None = None) -> datetime | None:
    value = form.get(field)
    if not value:
        return None
    try:
        naive = datetime.fromisoformat(value)
        if naive.tzinfo is not None:
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise DomainError(ReasonCode.INVALID_INPUT, f'Некоректна дата: {value}') from exc
    choice = form.get(field + '_fold', '')
    if choice not in ('', '0', '1'):
        raise DomainError(ReasonCode.INVALID_INPUT, 'Оберіть перше або друге входження локального часу.')
    parsed = local_to_utc(naive, zone, int(choice) if choice else None)
    # datetime-local передає щонайбільше мілісекунди. Не округлюємо збережений момент при F5 → «Зберегти».
    if previous is not None and parsed == previous.replace(microsecond=previous.microsecond // 1000 * 1000):
        return previous
    return parsed


def _model(model, **fields):
    try:
        return model(**fields)
    except ValidationError as exc:
        details = '; '.join(f"{'.'.join(str(p) for p in e['loc']) or 'форма'}: {e['msg']}" for e in exc.errors()[:5])
        raise DomainError(ReasonCode.INVALID_INPUT, 'Перевірте поля форми: ' + details) from exc


def _form_scoring(form: FormData) -> ScoringConfig:
    fields = ScoringConfig.model_fields.keys() & form.keys()
    if not fields:  # Старі форми не передавали жодного поля балів.
        return DEFAULT_SCORING
    values = {}
    for field in fields:
        try:
            values[field] = int(form[field])
        except (TypeError, ValueError) as exc:
            raise DomainError(ReasonCode.INVALID_INPUT, f'{field}: введіть ціле число.') from exc
    return _model(ScoringConfig, **values)


def build_router(catalog, optional_user: Callable[[Request], User | None]) -> APIRouter:
    router = APIRouter()
    sessions = catalog.session_service
    integrated = os.getenv('DEPLOYMENT_PROFILE') == 'integrated'

    def viewer(request: Request) -> User | None:
        request.state.user = optional_user(request)
        return request.state.user

    def require(request: Request) -> User:
        user = viewer(request)
        if user is None:
            raise DomainError(ReasonCode.UNAUTHENTICATED, 'Увійдіть, щоб продовжити.')
        return user

    async def form_of(request: Request, user: User) -> FormData:
        form = await request.form()
        sessions.verify_csrf(user, form.get('csrf_token'))
        return form

    def owned(user: User, event_id: str) -> store.EventRow:
        with connect() as tx:
            return store.owned_event(tx, event_id, user.user_id)

    # --- каталог подій і вхід -------------------------------------------------------------------
    @router.get('')
    def event_list(request: Request, q: str = '', state: str = ''):
        user = viewer(request)
        visible = catalog.event_service.list_events(user.user_id if user else None).items
        needle = q.strip().casefold()
        counts = {s.value: 0 for s in EventState}
        if state and state not in counts:
            return render_error(request, 422, 'Невідомий стан змагання. Скиньте фільтри каталогу.')
        events = []
        for event in visible:
            counts[event.state.value] += 1
            if (not state or event.state.value == state) and needle in event.title.casefold():
                events.append(event)
        return render(request, 'event_list.html', events=events, counts=counts, total=len(visible),
                      q=q.strip(), state=state, integrated=integrated)

    @router.get('/login')
    def sign_in(request: Request, event_id: str = ''):
        if viewer(request) is not None:
            return _see_other('/ui')
        return render(request, 'login.html', event_id=event_id)

    @router.post('/login')
    async def login(request: Request):
        form = await request.form()
        try:
            issued = await run_in_threadpool(sessions.authenticate, str(form.get('login', '')), str(form.get('password', '')))
        except DomainError as exc:
            return render(request, 'login.html', status=exc.status, error=exc.message,
                          login=form.get('login', ''), event_id=form.get('event_id', ''))
        from .runtime import set_session_cookies
        event_id = form.get('event_id', '')
        response = _see_other(str(request.url_for('event_detail', event_id=event_id).path)
                              if event_id and all(ch.isalnum() or ch in '-_:' for ch in event_id) else '/ui')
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
        return _see_other('/ui')

    # --- сторінка змагання ----------------------------------------------------------------------
    def event_page(request: Request, user: User | None, event_id: str, invite_code: str | None = None,
                   status: int = 200):
        at = utc_now()
        with connect() as tx:
            row = store.visible_event(tx, event_id, user.user_id if user else None)
        event = row.view(at)
        is_owner = user is not None and row.owner_id == user.user_id
        entry = catalog.entry_service.my_entry(event_id, user.user_id) if user and not is_owner else None
        cards = tracks = None
        solved = set()
        by_track = {}
        titles = {}
        open_count = 0
        if entry or is_owner:
            if entry:
                solved.update(catalog.progress_reader.get_solved_tasks(event_id, entry.entry_id).solved_tasks)
            cards = catalog.task_catalog.list_tasks(event_id, user.user_id, at).items
            tracks = catalog.task_catalog.list_tracks(event_id, user.user_id)
            if cards:
                with connect() as tx:
                    metadata = {task_id: (track, scoring) for task_id, track, scoring in tx.execute(
                        'SELECT task_id, track_id, scoring_config FROM tasks WHERE event_id=%s', (event_id,))}
                for card in cards:
                    track, scoring = metadata[card.task_id]
                    by_track.setdefault(track, []).append((card, scoring))
                    titles[card.task_id] = card.title
                    open_count += card.access_status == AccessStatus.OPEN
        response = render(request, 'event_detail.html', status=status, event=event, entry=entry, cards=cards,
                          tracks=tracks, by_track=by_track, titles=titles, solved=solved, open_count=open_count,
                          is_owner=is_owner, invite_code=invite_code, registration_open=event.state == EventState.SCHEDULED,
                          AccessStatus=AccessStatus, integrated=integrated)
        response.headers['Cache-Control'] = 'no-store'
        return response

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
        at = utc_now()
        detail = catalog.task_catalog.get_task(task_id, user.user_id, at)
        event = catalog.event_service.get_event(detail.card.event_id, user.user_id, at)
        with connect() as tx:
            scoring, prerequisite, track, owner_id = tx.execute(
                '''SELECT t.scoring_config, p.title, r.title, e.owner_id FROM tasks t
                   JOIN tracks r USING (event_id, track_id) JOIN events e USING (event_id)
                   LEFT JOIN tasks p ON p.task_id=t.prerequisite_task_id WHERE t.task_id=%s''', (task_id,)).fetchone()
        admin = attachments = None
        if owner_id == user.user_id:
            admin = catalog.task_catalog.preview_task(task_id, user.user_id)
            attachments = catalog.attachment_service.list_attachments(task_id, user.user_id)
        can_submit = (integrated and admin is None and event.state == EventState.LIVE
                      and detail.card.access_status == AccessStatus.OPEN)
        response = render(request, 'task_detail.html', detail=detail, event=event, track=track, admin=admin,
                          owner_attachments=attachments, prerequisite=prerequisite, scoring=scoring,
                          AccessStatus=AccessStatus, integrated=integrated,
                          idempotency_key=uuid4().hex if can_submit else None)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @router.post('/tasks/{task_id}/attachments/{attachment_id}/download')
    async def download(request: Request, task_id: str, attachment_id: str):
        user = require(request)
        await form_of(request, user)
        link = catalog.attachment_service.issue_link(task_id, attachment_id, user.user_id, utc_now())
        return _see_other(link.download_url)

    # --- панель організатора --------------------------------------------------------------------
    @router.get('/organizer')
    def organizer_dashboard(request: Request, state: str = ''):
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
                      state_filter=state if state in tuple(s.value for s in EventState) else '',
                      modules=catalog.module_registry.list_modules().items, integrated=integrated)

    def event_form_page(request: Request, user: User, event_id: str | None, status: int = 200,
                        edit_task: str | None = None, **extra):
        event = editing = module = None
        tasks, tracks = [], []
        track_tasks, task_titles = {}, {}
        attachments: dict = {}
        tolerance = '0'
        if event_id is not None:
            owned(user, event_id)
            event = catalog.event_service.get_event(event_id, user.user_id)
            module = catalog.module_registry.get_module(event.module_key, event.module_version)
            tracks = catalog.task_catalog.list_tracks(event_id, user.user_id)
            with connect() as tx:
                tasks = store.list_tasks(tx, event_id)
            for task in tasks:
                track_tasks.setdefault(task.track_id, []).append(task)
                task_titles[task.task_id] = task.title
            if edit_task is not None and event.state == EventState.DRAFT:
                editing = next((t for t in tasks if t.task_id == edit_task), None)
                if editing is None:
                    raise DomainError(ReasonCode.NOT_FOUND, 'Завдання не належить цій події.')
                if editing.checker_type == 'numeric_v1':
                    config = catalog.task_config_reader.get_config(editing.task_id, event.config_version)
                    tolerance = config.absolute_tolerance
            attachments = {t.task_id: catalog.attachment_service.list_attachments(t.task_id, user.user_id)
                           for t in tasks}
        return render(request, 'event_form.html', status=status, event=event, tracks=tracks, tasks=tasks,
                      attachments=attachments, modules=catalog.module_registry.list_modules().items,
                      tolerance=tolerance,
                      module=module, editing=editing, scoring=editing.scoring_config if editing else DEFAULT_SCORING,
                      track_tasks=track_tasks, task_titles=task_titles, file_count=sum(map(len, attachments.values())),
                      zone=(event.timezone if event else user.timezone), integrated=integrated, **extra)

    def studio_error(exc: DomainError, request: Request, user: User, event_id: str | None, anchor: str,
                     form: FormData | None = None, *, edit_task: str | None = None):
        if exc.reason_code not in (ReasonCode.INVALID_INPUT, ReasonCode.INVALID_TRANSITION,
                                   ReasonCode.INVALID_PREREQUISITE, ReasonCode.QUOTA_EXCEEDED,
                                   ReasonCode.SERVICE_UNAVAILABLE):
            raise exc
        # Відновлюємо тільки публічні поля редактора. Не передаємо Jinja конфігурацію перевірки чи файл.
        fields = ('title', 'description', 'timezone', 'mode', 'module_key', 'start_at', 'start_at_fold',
                  'end_at', 'end_at_fold', 'track_id', 'statement', 'unlock_rule', 'opens_at', 'opens_at_fold',
                  'prerequisite_task_id', 'checker_type', 'absolute_tolerance', *ScoringConfig.model_fields)
        values = {k: form[k] for k in fields if form is not None and isinstance(form.get(k), str)}
        return event_form_page(request, user, event_id, status=exc.status, edit_task=edit_task,
                               problem=exc.message, problem_at=anchor, form_values=values)

    def event_fields(form: FormData, event: store.EventRow | None = None) -> dict:
        fields = {'title': form.get('title'), 'description': form.get('description') or ''}
        if event is None or not event.published:
            zone = str(form.get('timezone') or (event.timezone if event else 'UTC'))
            fields.update(timezone=zone, mode=form.get('mode'), module_key=form.get('module_key'),
                          start_at=_parse_local(form, 'start_at', zone, event.start_at if event else None),
                          end_at=_parse_local(form, 'end_at', zone, event.end_at if event else None))
        return fields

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
        if not user.is_organizer:
            raise DomainError(ReasonCode.FORBIDDEN, 'Створювати події може лише організатор.')
        try:
            event = catalog.event_service.create_event(user.user_id, _model(EventCreate, **event_fields(form)))
        except DomainError as exc:
            return studio_error(exc, request, user, None, 'event-form', form)
        return _see_other(f'/ui/organizer/events/{event.event_id}')

    @router.get('/organizer/events/{event_id}')
    def edit_event(request: Request, event_id: str, edit_task: str | None = None):
        return event_form_page(request, require(request), event_id, edit_task=edit_task)

    @router.post('/organizer/events/{event_id}')
    async def update_event(request: Request, event_id: str):
        user = require(request)
        form = await form_of(request, user)
        event = owned(user, event_id)
        try:
            catalog.event_service.update_event(event_id, user.user_id, _model(EventEdit, **event_fields(form, event)))
        except DomainError as exc:
            return studio_error(exc, request, user, event_id, 'event-form', form)
        return _see_other(f'/ui/organizer/events/{event_id}#basics')

    @router.post('/organizer/events/{event_id}/tracks')
    async def create_track(request: Request, event_id: str):
        user = require(request)
        form = await form_of(request, user)
        try:
            catalog.task_catalog.create_track(event_id, user.user_id, _model(TrackInput, title=form.get('title')))
        except DomainError as exc:
            return studio_error(exc, request, user, event_id, 'track-form', form)
        return _see_other(f'/ui/organizer/events/{event_id}#tracks')

    @router.post('/organizer/events/{event_id}/tasks')
    async def save_task(request: Request, event_id: str):
        user = require(request)
        form = await form_of(request, user)
        event = owned(user, event_id)
        rule = form.get('unlock_rule')
        task_id = form.get('task_id') or None
        module = catalog.module_registry.get_module(event.module_key, event.module_version)
        previous_open = (catalog.task_catalog.preview_task(task_id, user.user_id).opens_at
                         if task_id and rule == 'at_time' else None)
        try:
            data = _model(TaskWrite, track_id=form.get('track_id'), title=form.get('title'),
                          statement=form.get('statement') or '', checker_type=form.get('checker_type'),
                          checker_version=form.get('checker_version'),
                          checker_config={k: form[k] for k in module.config_schema['properties']
                                          if k in form and (k != 'absolute_tolerance' or form[k] != '')},
                          scoring_config=_form_scoring(form), unlock_rule=rule,
                          opens_at=(_parse_local(form, 'opens_at', event.timezone, previous_open)
                                    if rule == 'at_time' else None),
                          prerequisite_task_id=(form.get('prerequisite_task_id') or None)
                          if rule == 'after_solve' else None)
            catalog.task_catalog.save_task(event_id, user.user_id, data, task_id)
        except DomainError as exc:
            return studio_error(exc, request, user, event_id, 'task-form', form, edit_task=task_id)
        return _see_other(f'/ui/organizer/events/{event_id}#tracks')

    @router.post('/organizer/tasks/{task_id}/text')
    async def edit_task_text(request: Request, task_id: str):
        user = require(request)
        form = await form_of(request, user)
        try:
            task = catalog.task_catalog.edit_task_text(task_id, user.user_id, _model(
                TaskTextEdit, title=form.get('title'), statement=form.get('statement') or ''))
        except DomainError as exc:
            event_id = catalog.task_catalog.preview_task(task_id, user.user_id).event_id
            return studio_error(exc, request, user, event_id, f'text-{task_id}', form)
        return _see_other(f'/ui/organizer/events/{task.event_id}#text-{task_id}')

    @router.post('/organizer/tasks/{task_id}/attachments')
    async def upload(request: Request, task_id: str):
        user = require(request)
        async with request.form() as form:
            sessions.verify_csrf(user, form.get('csrf_token'))
            event_id = catalog.task_catalog.preview_task(task_id, user.user_id).event_id
            file = form.get('file')
            try:
                if not isinstance(file, UploadFile) or not file.filename:
                    raise DomainError(ReasonCode.INVALID_INPUT, 'Оберіть файл.')
                await run_in_threadpool(catalog.attachment_service.store_attachment, task_id, user.user_id, file)
            except DomainError as exc:
                return studio_error(exc, request, user, event_id, f'files-{task_id}')
        return _see_other(f'/ui/organizer/events/{event_id}#files-{task_id}')

    @router.post('/organizer/events/{event_id}/publish')
    async def publish(request: Request, event_id: str):
        user = require(request)
        await form_of(request, user)
        try:
            catalog.event_service.publish_event(event_id, user.user_id)
        except DomainError as exc:
            return studio_error(exc, request, user, event_id, 'publication')
        return _see_other(f'/ui/organizer/events/{event_id}#publication')

    return router
