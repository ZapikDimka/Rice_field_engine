"""Порти каталогу для приймання (частина 2) у профілі integrated.

Сервіси каталогу синхронні (psycopg), приймання асинхронне (contracts/async_ports.py). Тому кожен виклик
іде в окремому потоці й не блокує цикл подій вузла API. Моделі каталогу (contracts/types) перетворюються
на однойменні моделі приймання (contracts/models) з тими самими полями. DomainError стає CompetitionError
з тим самим reason_code, а недоступна БД каталогу — service_unavailable (503).
"""
import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar
from uuid import uuid4

import psycopg
from fastapi import Request
from pydantic import TypeAdapter
from sqlalchemy import text

from competition_engine.contracts import models as intake
from competition_engine.contracts.async_transaction import Transaction
from competition_engine.contracts.enums import AccountRole, AuditAction, ReasonCode
from competition_engine.contracts.errors import CompetitionError, DomainError
from competition_engine.contracts.ports import ProgressPort
from .access import CatalogAccessService, TaskConfigReader
from .auth import CSRF_HEADER, SESSION_COOKIE, SessionService, User

T = TypeVar('T')
_STORED_CONFIG = TypeAdapter(intake.StoredTaskConfig)
# Методи, що не змінюють стан, не потребують CSRF (архітектура, §9).
SAFE_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})


def to_competition_error(exc: DomainError) -> CompetitionError:
    return CompetitionError(ReasonCode(exc.reason_code.value), exc.message)


async def _in_thread(fn: Callable[..., T], *args) -> T:
    try:
        return await asyncio.to_thread(fn, *args)
    except DomainError as exc:
        raise to_competition_error(exc) from exc
    except psycopg.OperationalError as exc:  # включно з PoolTimeout
        raise CompetitionError(ReasonCode.SERVICE_UNAVAILABLE, 'Каталог тимчасово недоступний.') from exc


class AsyncCatalogAccess:
    """CatalogAccessPort приймання поверх CatalogAccessService."""

    def __init__(self, service: CatalogAccessService):
        self._service = service

    async def resolve_event_entry(self, event_id: str, author_id: str) -> str:
        return await _in_thread(self._service.resolve_event_entry, event_id, author_id)

    async def resolve_access(self, task_id: str, author_id: str, received_at) -> intake.TaskAccessContext:
        context = await _in_thread(self._service.resolve_access, task_id, author_id, received_at)
        return intake.TaskAccessContext.model_validate(context.model_dump(mode='json'))


class AsyncTaskConfigReader:
    """TaskConfigReader приймання: закріплений еталон для підготовки відповіді та перевірки у worker."""

    def __init__(self, reader: TaskConfigReader | None = None):
        self._reader = reader or TaskConfigReader()

    async def get_config(self, task_id: str, config_version: int) -> intake.StoredTaskConfig:
        config = await _in_thread(self._reader.get_config, task_id, config_version)
        return _STORED_CONFIG.validate_python(config.model_dump())


class CatalogSessionResolver:
    """SessionResolverPort приймання: сесія з cookie каталогу, CSRF для запитів, що змінюють стан.

    Nginx віддає каталог і приймання з однієї адреси, тому cookie competition_session спільна.
    """

    def __init__(self, sessions: SessionService | None = None):
        self._sessions = sessions or SessionService()

    def _resolve(self, token: str, csrf_token: str | None, check_csrf: bool) -> User:
        user = self._sessions.resolve_user(token)
        if check_csrf:
            self._sessions.verify_csrf(user, csrf_token)
        return user

    async def resolve_session(self, request: Request) -> intake.SessionView:
        check_csrf = request.method not in SAFE_METHODS
        user = await _in_thread(self._resolve, request.cookies.get(SESSION_COOKIE, ''),
                                request.headers.get(CSRF_HEADER), check_csrf)
        return intake.SessionView(user_id=user.user_id, public_name=user.public_name,
                                  role=AccountRole(user.role.value), timezone=user.timezone)


class AsyncAuditWriter:
    """AuditWriterPort приймання: той самий запис, що й AuditWriter каталогу, але в транзакції приймання."""

    async def record(self, action: AuditAction, object_id: str | None, actor_id: str | None,
                     event_id: str | None, request_id: str, tx: Transaction) -> None:
        await tx.session.execute(
            text('''INSERT INTO audit_records (audit_id, actor_id, event_id, action, object_id, request_id)
                    VALUES (:audit_id, :actor_id, :event_id, :action, :object_id, :request_id)'''),
            {'audit_id': str(uuid4()), 'actor_id': actor_id, 'event_id': event_id,
             'action': AuditAction(action).value, 'object_id': object_id, 'request_id': request_id})


@dataclass(frozen=True)
class IntakePorts:
    catalog_access: AsyncCatalogAccess
    task_config_reader: AsyncTaskConfigReader
    session_resolver: CatalogSessionResolver
    audit_writer: AsyncAuditWriter


def build_intake_ports(progress_reader: ProgressPort | None = None,
                       sessions: SessionService | None = None) -> IntakePorts:
    """Порти для create_intake_app. Без progress_reader прогрес береться за DEPLOYMENT_PROFILE (ScoreLedger)."""
    if progress_reader is None:
        from .runtime import build_progress_reader
        progress_reader = build_progress_reader(os.getenv('DEPLOYMENT_PROFILE', 'integrated'))
    return IntakePorts(catalog_access=AsyncCatalogAccess(CatalogAccessService(progress_reader)),
                       task_config_reader=AsyncTaskConfigReader(),
                       session_resolver=CatalogSessionResolver(sessions),
                       audit_writer=AsyncAuditWriter())
