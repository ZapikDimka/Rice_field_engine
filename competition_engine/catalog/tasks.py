"""TaskCatalog: напрями, редагування завдань, каталог учасника і попередній перегляд (FR-02, FR-03, FR-06)."""
from datetime import datetime
from uuid import uuid4

from psycopg.types.json import Jsonb

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.ports import ProgressPort
from competition_engine.contracts.types import (
    AccessStatus, AttachmentStatus, AttachmentView, AuditAction, ReasonCode, TaskAdminView, TaskCard, TaskCards,
    TaskDetail, TaskTextEdit, TaskWrite, TrackInput, TrackView,
)
from . import store
from .access import access_for, resolve_viewer, solved_for
from .audit import AuditWriter
from .context import current_request_id
from .db import connect
from .modules import ModuleRegistry



def _require_draft(event: store.EventRow) -> None:
    if event.published:
        raise DomainError(ReasonCode.INVALID_TRANSITION,
                          'Подію опубліковано: умови заліку зафіксовані, змінюються лише тексти завдань.')


class TaskCatalog:
    def __init__(self, progress_reader: ProgressPort, module_registry: ModuleRegistry, audit_writer: AuditWriter):
        self._progress = progress_reader
        self._modules = module_registry
        self._audit = audit_writer

    # --- учасник ----------------------------------------------------------------------------------

    def list_tasks(self, event_id: str, user_id: str, at: datetime) -> TaskCards:
        with connect() as tx:
            event = store.visible_event(tx, event_id, user_id)
            viewer = resolve_viewer(tx, event, user_id)
            tasks = store.list_tasks(tx, event_id)
            stats = store.task_stats(tx, event_id)
        solved = solved_for(self._progress, event_id, viewer)
        return TaskCards(items=[self._card(t, access_for(viewer, t, event, solved, at), stats) for t in tasks])

    def get_task(self, task_id: str, user_id: str, at: datetime) -> TaskDetail:
        with connect() as tx:
            task = store.find_task(tx, task_id)
            if task is None:
                raise DomainError(ReasonCode.NOT_FOUND, 'Завдання не знайдено.')
            event = store.visible_event(tx, task.event_id, user_id)
            viewer = resolve_viewer(tx, event, user_id)
            stats = store.task_stats(tx, event.event_id)
            files = tx.execute('''SELECT attachment_id, file_name, size_bytes FROM attachments
                                  WHERE task_id=%s AND status=%s ORDER BY file_name, attachment_id''',
                               (task_id, AttachmentStatus.READY.value)).fetchall()
        solved = solved_for(self._progress, event.event_id, viewer)
        card = self._card(task, access_for(viewer, task, event, solved, at), stats)
        if card.access_status == AccessStatus.LOCKED:
            return TaskDetail(card=card, is_solved=task_id in solved)
        return TaskDetail(card=card, statement=task.statement, is_solved=task_id in solved,
                          attachments=[AttachmentView(attachment_id=a, file_name=n, size_bytes=s) for a, n, s in files])

    @staticmethod
    def _card(task: store.TaskRow, access: AccessStatus, stats: dict[str, tuple[int, int]]) -> TaskCard:
        unique_solves, ordinary_value = stats.get(task.task_id, (0, 0))
        return TaskCard(event_id=task.event_id, task_id=task.task_id, title=task.title,
                        unlock_rule=task.unlock_rule, opens_at=task.opens_at,
                        prerequisite_task_id=task.prerequisite_task_id, access_status=access,
                        unique_solves=unique_solves, ordinary_value=ordinary_value)

    # --- організатор ------------------------------------------------------------------------------

    def create_track(self, event_id: str, owner_id: str, data: TrackInput) -> TrackView:
        track_id = str(uuid4())
        with connect() as tx:
            _require_draft(store.owned_event(tx, event_id, owner_id, lock=True))
            tx.execute('''INSERT INTO tracks (track_id, event_id, title, sort_order)
                          SELECT %s, %s, %s, COALESCE(max(sort_order), 0) + 1 FROM tracks WHERE event_id=%s''',
                       (track_id, event_id, data.title, event_id))
        return TrackView(track_id=track_id, event_id=event_id, title=data.title)

    def list_tracks(self, event_id: str, viewer_id: str | None) -> list[TrackView]:
        with connect() as tx:
            store.visible_event(tx, event_id, viewer_id)
            rows = tx.execute('SELECT track_id, title FROM tracks WHERE event_id=%s ORDER BY sort_order, track_id',
                              (event_id,)).fetchall()
        return [TrackView(track_id=t, event_id=event_id, title=title) for t, title in rows]

    def save_task(self, event_id: str, owner_id: str, data: TaskWrite, task_id: str | None = None) -> TaskAdminView:
        """Створити (task_id=None) або повністю замінити завдання чернетки. Еталон зберігається лише як HMAC."""
        with connect() as tx:
            event = store.owned_event(tx, event_id, owner_id, lock=True)
            _require_draft(event)
            if task_id is not None:
                existing = store.find_task(tx, task_id)
                if existing is None or existing.event_id != event_id:
                    raise DomainError(ReasonCode.NOT_FOUND, 'Завдання не знайдено.')
            task_id = task_id or str(uuid4())
            if not tx.execute('SELECT 1 FROM tracks WHERE event_id=%s AND track_id=%s',
                              (event_id, data.track_id)).fetchone():
                raise DomainError(ReasonCode.INVALID_INPUT, 'Напрям не належить цій події.')
            if data.prerequisite_task_id is not None and (
                    data.prerequisite_task_id == task_id or not tx.execute(
                        'SELECT 1 FROM tasks WHERE event_id=%s AND task_id=%s',
                        (event_id, data.prerequisite_task_id)).fetchone()):
                raise DomainError(ReasonCode.INVALID_PREREQUISITE,
                                  'Попередник має бути іншим завданням тієї самої події.')
            module = self._modules.get_module(event.module_key, event.module_version)
            try:
                private = module.build_task_config(task_id, event.config_version, data.checker_type,
                                                   data.checker_version, data.checker_config, data.scoring_config)
            except ValueError as exc:
                raise DomainError(ReasonCode.INVALID_INPUT, str(exc)) from exc
            except RuntimeError as exc:  # немає FLAG_HMAC_KEY — помилка налаштування стенда
                raise DomainError(ReasonCode.SERVICE_UNAVAILABLE, str(exc)) from exc
            values = (data.track_id, data.title, data.statement, data.unlock_rule.value, data.opens_at,
                      data.prerequisite_task_id, data.checker_type, data.checker_version,
                      Jsonb(private.model_dump(mode='json')), Jsonb(data.scoring_config.model_dump(mode='json')),
                      event.config_version)
            tx.execute('''INSERT INTO tasks (track_id, title, statement, unlock_rule, opens_at, prerequisite_task_id,
                                             checker_type, checker_version, checker_config_private, scoring_config,
                                             config_version, task_id, event_id)
                          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                          ON CONFLICT (task_id) DO UPDATE SET
                            track_id=EXCLUDED.track_id, title=EXCLUDED.title, statement=EXCLUDED.statement,
                            unlock_rule=EXCLUDED.unlock_rule, opens_at=EXCLUDED.opens_at,
                            prerequisite_task_id=EXCLUDED.prerequisite_task_id, checker_type=EXCLUDED.checker_type,
                            checker_version=EXCLUDED.checker_version,
                            checker_config_private=EXCLUDED.checker_config_private,
                            scoring_config=EXCLUDED.scoring_config, config_version=EXCLUDED.config_version''',
                       (*values, task_id, event_id))
            self._audit.record(AuditAction.TASK_SAVED, task_id, owner_id, event_id, current_request_id(), tx)
            return store.find_task(tx, task_id).admin_view()

    def replace_draft_task(self, task_id: str, owner_id: str, data: TaskWrite) -> TaskAdminView:
        return self.save_task(self._owned_task(task_id, owner_id).event_id, owner_id, data, task_id)

    def edit_task_text(self, task_id: str, owner_id: str, data: TaskTextEdit) -> TaskAdminView:
        """FR-05: назву й умову можна уточнити і після старту; зміна потрапляє в журнал."""
        changes = {name: getattr(data, name) for name in data.model_fields_set}
        with connect() as tx:
            task = self._owned_task(task_id, owner_id, tx)
            assignments = ', '.join(f'{name}=%s' for name in changes)  # лише title/statement
            tx.execute(f'UPDATE tasks SET {assignments} WHERE task_id=%s', (*changes.values(), task_id))
            self._audit.record(AuditAction.TASK_SAVED, task_id, owner_id, task.event_id, current_request_id(), tx)
            return store.find_task(tx, task_id).admin_view()

    def preview_task(self, task_id: str, owner_id: str) -> TaskAdminView:
        return self._owned_task(task_id, owner_id).admin_view()

    def _owned_task(self, task_id: str, owner_id: str, tx=None) -> store.TaskRow:
        if tx is None:
            with connect() as own:
                return self._owned_task(task_id, owner_id, own)
        task = store.find_task(tx, task_id)
        if task is None:
            raise DomainError(ReasonCode.NOT_FOUND, 'Завдання не знайдено.')
        store.owned_event(tx, task.event_id, owner_id)
        return task
