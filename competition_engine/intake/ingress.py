from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone

from fastapi import Request, Response
from fastapi.routing import APIRoute

from competition_engine.contracts.enums import IngressStatus, ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.contracts.models import IngressRunView
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.models import IngressRunModel
from competition_engine.intake.repository import SubmissionRepository


class ReceiptClockMiddleware(APIRoute):
    """
    Обгортка маршруту подання. Читає тіло один раз (Request його кешує) до розбору JSON,
    автентифікації та доступу до БД. У тому самому виконанні ASGI тримає допуск до
    готової відповіді або повного розкручування стека, зокрема при скасуванні запиту.
    """

    async def capture_received_at(self, request: Request) -> datetime:
        body = await request.body()
        max_body_bytes = request.app.state.settings.submission_max_bytes
        if len(body) > max_body_bytes:
            raise CompetitionError(
                ReasonCode.QUOTA_EXCEEDED,
                f"Розмір тіла запиту перевищує {max_body_bytes} байтів",
            )

        captured = datetime.now(timezone.utc)
        request.state.received_at = captured
        return captured

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def handle_submission(request: Request) -> Response:
            received_at = await self.capture_received_at(request)
            # Між фіксацією часу і реєстрацією немає точки перемикання корутин.
            with request.app.state.ingress_tracker.track_receipt(request.path_params["task_id"], received_at):
                return await handle(request)

        return handle_submission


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
        self._receipts: dict[str, dict[object, datetime]] = defaultdict(dict)

    @contextmanager
    def track_receipt(self, task_id: str, received_at: datetime) -> Iterator[None]:
        """Синхронний допуск за завданням із маршруту, ще до визначення події та автора."""
        ticket = object()
        active = self._receipts[task_id]
        active[ticket] = received_at
        try:
            yield
        finally:
            del active[ticket]
            if not active:
                del self._receipts[task_id]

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
            # Без await: скасування під час відкату не залишає лічильник активним.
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

    async def drain_event(
        self, event_id: str, *, window: tuple[datetime, datetime] | None = None, task_ids: Sequence[str] = (),
    ) -> list[str]:
        """
        За вікном і списком завдань відкладає закриття, поки є вчасні запити цієї події.
        Без вікна закриває допуск безумовно. Чекає активних COMMIT вже відкритих запусків.
        Повертає ID щойно закритих запусків цього процесу; не підтверджує чужих.
        """
        async with self._lock:
            if window is not None:
                start_at, end_at = window
                # Дедлайн БД вже минув. Дочікуємось його й на годиннику цього API:
                # після цього множина вчасних квитків може лише зменшуватися.
                if datetime.now(timezone.utc) < end_at or any(
                    start_at <= received_at < end_at
                    for task_id in task_ids if task_id in self._receipts
                    for received_at in self._receipts[task_id].values()
                ):
                    return []  # наступний такт спробує знову, решта подій не чекає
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