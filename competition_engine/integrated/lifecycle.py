"""Годинник життєвого циклу події у кожному вузлі API профілю integrated.

Каталог зберігає опубліковану подію зі станом scheduled і показує live/finalizing лише як похідний стан
(catalog/rules.py effective_state). Видавець рейтингу (scoring/runtime.py publish_loop) обирає події за
збереженим станом, а бар'єр фіналізації (scoring/publisher.py) чекає запуск ingress_run від кожного
вузла з EXPECTED_INGRESS_IDS і підтвердження drained. Цей цикл з'єднує три модулі, не змінюючи їх:

1. Зберігає переходи scheduled → live → finalizing за часом БД (clock_timestamp, як у видавця).
2. Для live-події відкриває запуск приймання цього вузла ще до першої спроби.
3. Після end_at + DRAIN_GRACE_MS закриває приймання події на вузлі (IngressTracker.drain_event).
   Якщо вузол не мав жодного запуску для події, реєструє й одразу закриває порожній запуск: без
   жодного запуску вузол не міг прийняти спробу (submissions.ingress_run_id — FK на ingress_runs).

Усі кроки ідемпотентні: UPDATE з умовою на стан, а кожен вузол реєструє й закриває лише власні запуски.
Запуск, що залишився від попереднього (аварійно завершеного) процесу цього вузла, не закривається:
бар'єр навмисно вважає його можливою втратою квитанцій (див. docs/integrated.md, «Відкриті питання»).
"""
from __future__ import annotations

import asyncio
import logging
import os

from sqlalchemy import text

from competition_engine.contracts.async_transaction import Transaction
from competition_engine.contracts.enums import ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.ingress import IngressTracker
from competition_engine.intake.models import IngressRunModel
from competition_engine.intake.repository import SubmissionRepository

log = logging.getLogger('competition.integrated.lifecycle')

DEFAULT_LIFECYCLE_INTERVAL_MS = 1000
# Запас після end_at: вчасний запит, отриманий до дедлайну, встигає дійти до track_inflight.
DEFAULT_DRAIN_GRACE_MS = 2000

_TO_LIVE = text('''UPDATE events SET state = 'live'
                    WHERE state = 'scheduled' AND start_at <= clock_timestamp() AND end_at > clock_timestamp()''')
_TO_FINALIZING = text('''UPDATE events SET state = 'finalizing'
                          WHERE state IN ('scheduled', 'live') AND end_at <= clock_timestamp()''')
_ACTIVE = text('''
SELECT e.event_id, e.state,
       e.end_at + make_interval(secs => :grace) <= clock_timestamp() AS drain_due,
       EXISTS (SELECT 1 FROM ingress_runs r
               WHERE r.event_id = e.event_id AND r.ingress_id = :ingress_id) AS has_run
  FROM events e
 WHERE e.state IN ('live', 'finalizing')
 ORDER BY e.event_id
''')
_LOCK_EVENT = text('SELECT state FROM events WHERE event_id = :event_id FOR KEY SHARE')


class IntegratedSubmissionRepository(SubmissionRepository):
    async def insert_ingress_run(self, run: IngressRunModel, tx: Transaction) -> IngressRunModel:
        # Фіналізатор тримає FOR UPDATE. Після штатного рестарту він міг уже врахувати
        # попередній drained: новий запуск або видимий його бар'єру, або не відкривається.
        state = await tx.session.scalar(_LOCK_EVENT, {'event_id': run.event_id})
        if state == 'finished':
            raise CompetitionError(ReasonCode.EVENT_CLOSED, 'Подія вже має фінальний рейтинг')
        return await super().insert_ingress_run(run, tx)


class LifecycleTicker:
    def __init__(self, db: DatabaseManager, tracker: IngressTracker, ingress_id: str,
                 interval_s: float | None = None, drain_grace_s: float | None = None) -> None:
        self._db = db
        self._tracker = tracker
        self._ingress_id = ingress_id
        self._interval_s = interval_s if interval_s is not None else \
            int(os.getenv('LIFECYCLE_INTERVAL_MS', str(DEFAULT_LIFECYCLE_INTERVAL_MS))) / 1000
        self._grace_s = drain_grace_s if drain_grace_s is not None else \
            int(os.getenv('DRAIN_GRACE_MS', str(DEFAULT_DRAIN_GRACE_MS))) / 1000
        if self._interval_s <= 0 or self._grace_s < 0:
            raise ValueError('LIFECYCLE_INTERVAL_MS має бути додатним, DRAIN_GRACE_MS — невід’ємним')

    async def tick(self) -> None:
        async with self._db.transaction() as tx:
            await tx.session.execute(_TO_LIVE)
            await tx.session.execute(_TO_FINALIZING)
        async with self._db.transaction() as tx:
            rows = (await tx.session.execute(_ACTIVE, {'grace': self._grace_s,
                                                       'ingress_id': self._ingress_id})).all()
        for event_id, state, drain_due, has_run in rows:
            if state == 'live' or (drain_due and not has_run):
                try:
                    await self._tracker.ensure_run_for_event(event_id=event_id, ingress_id=self._ingress_id)
                except CompetitionError as exc:
                    if exc.reason_code != ReasonCode.EVENT_CLOSED:
                        raise
                    continue
            if state == 'finalizing' and drain_due:
                drained = await self._tracker.drain_event(event_id)
                if drained:
                    log.info('Подія %s: вузол %s закрив приймання, drained %s', event_id, self._ingress_id, drained)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            started = asyncio.get_running_loop().time()
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # БД тимчасово недоступна тощо: наступний такт повторить ідемпотентні кроки
                log.exception('Такт життєвого циклу подій не вдався')
            elapsed = asyncio.get_running_loop().time() - started
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=max(0.0, self._interval_s - elapsed))
            except asyncio.TimeoutError:
                pass
