"""EntryService: особиста участь і команди. Склад фіксується на старті (D-04)."""
import hashlib
import secrets
from datetime import datetime
from uuid import uuid4

from psycopg.errors import UniqueViolation

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.types import (
    AuditAction, EntryKind, EntryRegistration, EntryRequest, EntryView, EventMode, ReasonCode,
    RegistrationAction,
)
from . import store
from .audit import AuditWriter
from .context import current_request_id
from .db import connect
from .zones import utc_now


def invite_digest(code: str) -> bytes:
    return hashlib.sha256(code.strip().encode('utf-8')).digest()


class EntryService:
    def __init__(self, audit_writer: AuditWriter):
        self._audit = audit_writer

    def register_entry(self, event_id: str, user_id: str, data: EntryRequest,
                       at: datetime | None = None) -> EntryRegistration:
        at = at or utc_now()
        try:
            with connect() as tx:
                return self._register(tx, event_id, user_id, data, at)
        except UniqueViolation as exc:  # паралельна реєстрація тієї самої особи
            raise DomainError(ReasonCode.INVALID_TRANSITION, 'Ви вже берете участь у цій події.') from exc

    def _register(self, tx, event_id, user_id, data: EntryRequest, at) -> EntryRegistration:
        event = store.visible_event(tx, event_id, user_id)
        if event.owner_id == user_id:
            raise DomainError(ReasonCode.FORBIDDEN, 'Організатор не бере участі у власній події.')
        if not event.published:
            raise DomainError(ReasonCode.REGISTRATION_CLOSED, 'Реєстрація відкривається після публікації.')
        if at >= event.start_at:
            raise DomainError(ReasonCode.REGISTRATION_CLOSED, 'Склад зафіксовано на старті; реєстрацію закрито.')
        if store.entry_of(tx, event_id, user_id) is not None:
            raise DomainError(ReasonCode.INVALID_TRANSITION, 'Ви вже берете участь у цій події.')
        team_mode = event.mode == EventMode.TEAM
        if (data.action == RegistrationAction.INDIVIDUAL) == team_mode:
            raise DomainError(ReasonCode.INVALID_INPUT,
                              'У командній події створіть команду або приєднайтесь за кодом.' if team_mode
                              else 'Це особиста подія: оберіть особисту участь.')
        invite_code = None
        if data.action == RegistrationAction.JOIN_TEAM:
            row = tx.execute('''SELECT entry_id, display_name FROM entries
                                WHERE event_id=%s AND kind='team' AND invite_digest=%s''',
                             (event_id, invite_digest(data.invite_code))).fetchone()
            if row is None:
                raise DomainError(ReasonCode.NOT_FOUND, 'Команду з таким кодом запрошення не знайдено.')
            entry_id, display_name = row
            kind = EntryKind.TEAM
        else:
            entry_id = str(uuid4())
            if data.action == RegistrationAction.CREATE_TEAM:
                kind, display_name = EntryKind.TEAM, data.display_name
                invite_code = secrets.token_urlsafe(12)
                digest = invite_digest(invite_code)
            else:
                kind, digest = EntryKind.INDIVIDUAL, None
                display_name = data.display_name or tx.execute(
                    'SELECT public_name FROM users WHERE user_id=%s', (user_id,)).fetchone()[0]
            tx.execute('''INSERT INTO entries (entry_id, event_id, kind, display_name, invite_digest)
                          VALUES (%s,%s,%s,%s,%s)''', (entry_id, event_id, kind.value, display_name, digest))
        tx.execute('INSERT INTO memberships (event_id, entry_id, user_id) VALUES (%s,%s,%s)',
                   (event_id, entry_id, user_id))
        if kind == EntryKind.TEAM:
            self._audit.record(AuditAction.TEAM_JOINED, entry_id, user_id, event_id, current_request_id(), tx)
        return EntryRegistration(entry=EntryView(entry_id=entry_id, event_id=event_id, kind=kind,
                                                 display_name=display_name), invite_code=invite_code)

    def leave_entry(self, event_id: str, user_id: str, at: datetime | None = None) -> None:
        at = at or utc_now()
        with connect() as tx:
            event = store.visible_event(tx, event_id, user_id)
            if at >= event.start_at:
                raise DomainError(ReasonCode.REGISTRATION_CLOSED, 'Після старту склад змінити не можна.')
            row = tx.execute('DELETE FROM memberships WHERE event_id=%s AND user_id=%s RETURNING entry_id',
                             (event_id, user_id)).fetchone()
            if row is None:
                raise DomainError(ReasonCode.NOT_FOUND, 'Ви не берете участі в цій події.')
            # Остання людина виходить — запис заліку зникає разом з кодом запрошення.
            tx.execute('''DELETE FROM entries e WHERE e.event_id=%s AND e.entry_id=%s
                          AND NOT EXISTS (SELECT 1 FROM memberships m WHERE m.event_id=e.event_id
                                          AND m.entry_id=e.entry_id)''', (event_id, row[0]))

    def my_entry(self, event_id: str, user_id: str) -> EntryView | None:
        with connect() as tx:
            row = tx.execute('''SELECT e.entry_id, e.kind, e.display_name FROM memberships m
                                JOIN entries e USING (event_id, entry_id)
                                WHERE m.event_id=%s AND m.user_id=%s''', (event_id, user_id)).fetchone()
        return EntryView(entry_id=row[0], event_id=event_id, kind=row[1], display_name=row[2]) if row else None
