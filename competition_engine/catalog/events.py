"""EventService: життєвий цикл події; після публікації правила заліку зафіксовані (FR-01, FR-04, FR-05)."""
from datetime import datetime
from uuid import uuid4

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.types import (
    AccountRole, AttachmentStatus, AuditAction, EventCreate, EventEdit, EventState, EventView, Events,
    ReasonCode, UnlockRule,
)
from . import store
from .audit import AuditWriter
from .context import current_request_id
from .db import connect
from .modules import ModuleRegistry
from .rules import effective_state, find_cycle
from .zones import require_zone, utc_now

# Після публікації змінюються лише пояснювальні тексти (FR-05).
_PUBLISHED_EDITABLE = {'title', 'description'}


class EventService:
    def __init__(self, module_registry: ModuleRegistry, audit_writer: AuditWriter):
        self._modules = module_registry
        self._audit = audit_writer

    def list_events(self, viewer_id: str | None, at: datetime | None = None) -> Events:
        at = at or utc_now()
        with connect() as tx:
            return Events(items=[e.view(at) for e in store.list_events(tx, viewer_id)])

    def get_event(self, event_id: str, viewer_id: str | None, at: datetime | None = None) -> EventView:
        with connect() as tx:
            return store.visible_event(tx, event_id, viewer_id).view(at or utc_now())

    def create_event(self, owner_id: str, data: EventCreate) -> EventView:
        require_zone(data.timezone)
        if data.start_at >= data.end_at:
            raise DomainError(ReasonCode.INVALID_INPUT, 'Початок має бути раніше за кінець.')
        module = self._modules.get_module(data.module_key)
        event_id = str(uuid4())
        with connect() as tx:
            role = tx.execute('SELECT role FROM users WHERE user_id=%s', (owner_id,)).fetchone()
            if role is None or role[0] != AccountRole.ORGANIZER:
                raise DomainError(ReasonCode.FORBIDDEN, 'Створювати події може лише організатор.')
            tx.execute('''INSERT INTO events (event_id, owner_id, title, description, mode, timezone, start_at,
                                              end_at, module_key, module_version)
                          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                       (event_id, owner_id, data.title, data.description, data.mode.value, data.timezone,
                        data.start_at, data.end_at, module.module_key, module.version))
            self._audit.record(AuditAction.EVENT_CREATED, event_id, owner_id, event_id, current_request_id(), tx)
            return store.find_event(tx, event_id).view(utc_now())

    def update_event(self, event_id: str, owner_id: str, data: EventEdit) -> EventView:
        changes = {name: getattr(data, name) for name in data.model_fields_set}
        with connect() as tx:
            event = store.owned_event(tx, event_id, owner_id, lock=True)
            if event.published and not changes.keys() <= _PUBLISHED_EDITABLE:
                raise DomainError(ReasonCode.INVALID_TRANSITION,
                                  'Після публікації змінюються лише назва та опис; розклад і правила зафіксовані.')
            if 'timezone' in changes:
                require_zone(changes['timezone'])
            if (changes.get('start_at', event.start_at) >= changes.get('end_at', event.end_at)):
                raise DomainError(ReasonCode.INVALID_INPUT, 'Початок має бути раніше за кінець.')
            if 'module_key' in changes and changes['module_key'] != event.module_key:
                if tx.execute('SELECT 1 FROM tasks WHERE event_id=%s LIMIT 1', (event_id,)).fetchone():
                    raise DomainError(ReasonCode.INVALID_INPUT, 'Модуль не можна змінити, поки в події є завдання.')
                changes['module_version'] = self._modules.get_module(changes['module_key']).version
            if 'mode' in changes:
                if tx.execute('SELECT 1 FROM entries WHERE event_id=%s LIMIT 1', (event_id,)).fetchone():
                    raise DomainError(ReasonCode.INVALID_INPUT, 'Режим не можна змінити після реєстрацій.')
                changes['mode'] = changes['mode'].value
            assignments = ', '.join(f'{name}=%s' for name in changes)  # імена — лише поля EventEdit
            tx.execute(f'UPDATE events SET {assignments} WHERE event_id=%s', (*changes.values(), event_id))
            self._audit.record(AuditAction.EVENT_EDITED, event_id, owner_id, event_id, current_request_id(), tx)
            return store.find_event(tx, event_id).view(utc_now())

    def publish_event(self, event_id: str, owner_id: str, at: datetime | None = None) -> EventView:
        at = at or utc_now()
        with connect() as tx:
            event = store.owned_event(tx, event_id, owner_id, lock=True)
            if event.published:
                raise DomainError(ReasonCode.INVALID_TRANSITION, 'Подію вже опубліковано.')
            if at >= event.end_at:
                raise DomainError(ReasonCode.INVALID_TRANSITION, 'Подія вже завершилась; публікувати пізно.')
            module = self._modules.get_module(event.module_key, event.module_version)
            tasks = store.list_tasks(tx, event_id)
            problems = []
            for task in tasks:
                if task.unlock_rule == UnlockRule.AT_TIME and not event.start_at <= task.opens_at < event.end_at:
                    problems.append(f'«{task.title}»: час відкриття поза вікном змагання')
                if task.checker_type not in module.checker_types or task.checker_version != module.checker_version:
                    problems.append(f'«{task.title}»: перевірка {task.checker_type} v{task.checker_version} '
                                    f'не підтримується модулем {module.module_key} v{module.version}')
            # failed учасникам не видно і публікацію не блокує; staged означає незавершений запис.
            not_ready = tx.execute('''SELECT a.file_name FROM attachments a JOIN tasks t USING (task_id)
                                      WHERE t.event_id=%s AND a.status = %s ORDER BY a.file_name''',
                                   (event_id, AttachmentStatus.STAGED.value)).fetchall()
            problems += [f'вкладення «{name}» ще записується' for (name,) in not_ready]
            if problems:
                raise DomainError(ReasonCode.INVALID_INPUT, 'Публікацію заблоковано: ' + '; '.join(problems) + '.')
            cycle = find_cycle({t.task_id: t.prerequisite_task_id for t in tasks})
            if cycle:
                titles = {t.task_id: t.title for t in tasks}
                raise DomainError(ReasonCode.INVALID_PREREQUISITE,
                                  'Цикл передумов блокує публікацію: ' + ' → '.join(titles[t] for t in cycle) + '.')
            state = effective_state(EventState.SCHEDULED, event.start_at, event.end_at, at)
            # Фіксуємо версію правил: завдання і подія мають однаковий config_version (його читає залік).
            tx.execute('UPDATE tasks SET config_version=%s WHERE event_id=%s', (event.config_version, event_id))
            tx.execute('UPDATE events SET state=%s, published_at=%s WHERE event_id=%s',
                       (state.value, at, event_id))
            self._audit.record(AuditAction.EVENT_PUBLISHED, event_id, owner_id, event_id, current_request_id(), tx)
            return store.find_event(tx, event_id).view(at)
