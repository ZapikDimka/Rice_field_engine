from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from competition_engine.config import Settings, get_settings
from competition_engine.contracts.enums import IngressStatus, ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.contracts.models import ErrorResponse, IngressRunView, ensure_utc
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.models import IngressRunModel
from competition_engine.intake.repository import SubmissionRepository


class ReceiptClockMiddleware(BaseHTTPMiddleware):
    """
    Middleware приймання (об'єкт receipt_clock).
    Фіксує мітку серверного часу UTC одразу після повного отримання тіла запиту,
    до будь-якого очікування БД, і зберігає її в request.state.received_at.
    """

    def __init__(
        self,
        app: ASGIApp,
        max_body_bytes: int | None = None,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(app)
        cfg = settings or get_settings()
        self._max_body_bytes = max_body_bytes if max_body_bytes is not None else cfg.submission_max_bytes

    async def capture_received_at(self, request: Request) -> datetime:
        existing = getattr(request.state, "received_at", None)
        if isinstance(existing, datetime):
            return ensure_utc(existing)

        body = await request.body()
        if len(body) > self._max_body_bytes:
            raise CompetitionError(
                ReasonCode.QUOTA_EXCEEDED,
                f"Request body exceeds limit of {self._max_body_bytes} bytes",
            )

        captured = datetime.now(timezone.utc)
        request.state.received_at = captured
        return captured

    async def dispatch(self, request: Request, call_next: Callable[[Request], Response]) -> Response:
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = request_id

        if request.method == "POST" and request.url.path.endswith("/submissions"):
            try:
                await self.capture_received_at(request)
            except CompetitionError as exc:
                err = ErrorResponse(
                    reason_code=exc.reason_code,
                    message=exc.message,
                    request_id=request_id,
                )
                return JSONResponse(
                    status_code=exc.status_code,
                    content=err.model_dump(mode="json"),
                    headers={"X-Request-ID": request_id},
                )

        response = await call_next(request)
        response.headers.setdefault("X-Request-ID", request_id)
        return response


@dataclass
class _RunState:
    event_id: str
    status: IngressStatus
    active_requests: int = 0
    zero_active_event: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.zero_active_event.set()


class IngressTracker:
    """
    Облік активних запусків вузла приймання для безпечної фіналізації (об'єкт ingress_tracker).
    Під одним локальним блокуванням керує допуском нових запитів та переходом у стан drained.
    """

    def __init__(
        self,
        db_manager: DatabaseManager,
        repo: SubmissionRepository | None = None,
    ) -> None:
        self._db = db_manager
        self._repo = repo or SubmissionRepository()
        self._lock = asyncio.Lock()
        self._runs: dict[str, _RunState] = {}
        self._active_run_by_event: dict[str, str] = {}
        self._closed_events: set[str] = set()
        self._stopping = False

    def _check_open(self, event_id: str) -> None:
        if self._stopping or event_id in self._closed_events:
            raise CompetitionError(ReasonCode.SERVICE_UNAVAILABLE, "Приймання нових подань закрито")

    async def start_run(
        self,
        event_id: str,
        ingress_id: str,
        ingress_run_id: str | None = None,
    ) -> IngressRunView:
        async with self._lock:
            self._check_open(event_id)
            return await self._start_run_locked(event_id, ingress_id, ingress_run_id)

    async def _start_run_locked(
        self, event_id: str, ingress_id: str, ingress_run_id: str | None = None
    ) -> IngressRunView:
        run_id = ingress_run_id or f"run-{ingress_id}-{uuid.uuid4().hex[:12]}"
        started_at = datetime.now(timezone.utc)

        async with self._db.transaction() as tx:
            model = IngressRunModel(
                ingress_run_id=run_id,
                event_id=event_id,
                ingress_id=ingress_id,
                status=IngressStatus.ACCEPTING.value,
                started_at=started_at,
                drained_at=None,
            )
            await self._repo.insert_ingress_run(model, tx)

        self._runs[run_id] = _RunState(event_id=event_id, status=IngressStatus.ACCEPTING)
        self._active_run_by_event[event_id] = run_id

        return IngressRunView(
            ingress_run_id=run_id,
            event_id=event_id,
            ingress_id=ingress_id,
            status=IngressStatus.ACCEPTING,
            started_at=started_at,
            drained_at=None,
        )

    async def ensure_run_for_event(self, event_id: str, ingress_id: str) -> str:
        """Повертає активний ingress_run_id для події або створює новий при першому зверненні."""
        async with self._lock:
            self._check_open(event_id)
            existing_id = self._active_run_by_event.get(event_id)
            if existing_id is not None:
                return existing_id
            return (await self._start_run_locked(event_id, ingress_id)).ingress_run_id

    @asynccontextmanager
    async def track_inflight(self, ingress_run_id: str) -> AsyncIterator[None]:
        """
        Реєструє активне приймання на час виконання транзакції в БД.
        Якщо вузол уже закриває приймання (draining/drained), відхиляє новий запит.
        """
        async with self._lock:
            state = self._runs.get(ingress_run_id)
            if state is None or state.status != IngressStatus.ACCEPTING:
                raise CompetitionError(
                    ReasonCode.SERVICE_UNAVAILABLE,
                    "Немає відкритого запуску приймання цього процесу",
                )
            self._check_open(state.event_id)
            state.active_requests += 1
            state.zero_active_event.clear()

        try:
            yield
        finally:
            async with self._lock:
                state.active_requests -= 1
                if state.active_requests == 0:
                    state.zero_active_event.set()

    async def drain_run(self, ingress_run_id: str) -> None:
        """
        Закриває допуск нових запитів під блокуванням, очікує завершення всіх
        активних COMMIT у БД і фіксує статус drained.
        """
        async with self._lock:
            state = self._runs.get(ingress_run_id)
            if state is None or state.status == IngressStatus.DRAINED:
                return
            if state.status == IngressStatus.ACCEPTING:
                async with self._db.transaction() as tx:
                    await self._repo.update_ingress_run_status(
                        ingress_run_id, IngressStatus.DRAINING, None, tx
                    )
                state.status = IngressStatus.DRAINING
                if self._active_run_by_event.get(state.event_id) == ingress_run_id:
                    del self._active_run_by_event[state.event_id]

        await state.zero_active_event.wait()

        async with self._lock:
            if state.status != IngressStatus.DRAINED:
                async with self._db.transaction() as tx:
                    await self._repo.update_ingress_run_status(
                        ingress_run_id, IngressStatus.DRAINED, datetime.now(timezone.utc), tx
                    )
                state.status = IngressStatus.DRAINED

    async def drain_event(self, event_id: str) -> list[str]:
        """
        Після дедлайну: закриває приймання події на цьому вузлі й переводить у drained
        усі запуски цього процесу для події. Повертає ID щойно закритих запусків.
        Запуски попередніх процесів вузла не чіпає: зниклий запуск не підтверджується.
        """
        async with self._lock:
            self._closed_events.add(event_id)
            pending = [
                run_id
                for run_id, state in self._runs.items()
                if state.event_id == event_id and state.status != IngressStatus.DRAINED
            ]
        for run_id in pending:
            await self.drain_run(run_id)
        return pending

    async def shutdown(self) -> None:
        """На штатній зупинці закриває весь допуск, але підтверджує лише запуски цього процесу."""
        async with self._lock:
            self._stopping = True
            pending = [run_id for run_id, state in self._runs.items() if state.status != IngressStatus.DRAINED]
        for run_id in pending:
            await self.drain_run(run_id)