"""Годинник життєвого циклу події у кожному вузлі API профілю integrated.

Каталог зберігає опубліковану подію зі станом scheduled і показує live/finalizing лише як похідний стан
(catalog/rules.py effective_state). Видавець рейтингу (scoring/runtime.py publish_loop) обирає події за
збереженим станом, а бар'єр фіналізації (scoring/publisher.py) чекає запуск ingress_run від кожного
вузла з EXPECTED_INGRESS_IDS і підтвердження drained. Цей цикл з'єднує три модулі, не змінюючи їх:

1. Зберігає переходи scheduled → live → finalizing за часом БД (clock_timestamp, як у видавця).
2. Для live-події відкриває запуск приймання цього вузла ще до першої спроби.
3. Після end_at + DRAIN_GRACE_MS намагається закрити приймання. Навіть якщо запуску ще не було,
   реєструє його; підтверджує drained лише після обробки всіх тіл, прийнятих у вікні цієї події.
   Незавершене передавання, запізнілі запити та запити до завдань інших подій не затримують бар'єр.

Усі кроки ідемпотентні: UPDATE з умовою на стан, а кожен вузол реєструє й закриває лише власні запуски.
Аварійні запуски звіряє IngressOwnership при захопленні вузла, а не такт за таймером.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime

from sqlalchemy import text

from competition_engine.contracts.async_transaction import Transaction
from competition_engine.contracts.enums import IngressStatus, ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.ingress import IngressTracker
from competition_engine.intake.models import IngressRunModel, SubmissionModel
from competition_engine.intake.repository import SubmissionRepository
from .recovery import IngressOwnership

log = logging.getLogger('competition.integrated.lifecycle')

DEFAULT_LIFECYCLE_INTERVAL_MS = 1000
# Затримка першої спроби закриття, а не обмеження на тривалість обробки вчасного запиту.
DEFAULT_DRAIN_GRACE_MS = 2000

_TO_LIVE = text('''UPDATE events SET state = 'live'
                    WHERE state = 'scheduled' AND start_at <= clock_timestamp() AND end_at > clock_timestamp()''')
_TO_FINALIZING = text('''UPDATE events SET state = 'finalizing'
                          WHERE state IN ('scheduled', 'live') AND end_at <= clock_timestamp()''')
_ACTIVE = text('''
SELECT e.event_id, e.state, e.start_at, e.end_at,
       e.end_at + make_interval(secs => :grace) <= clock_timestamp() AS drain_due,
       EXISTS (SELECT 1 FROM ingress_runs r
               WHERE r.event_id = e.event_id AND r.ingress_id = :ingress_id) AS has_run,
       CASE WHEN e.state = 'finalizing' THEN
           ARRAY(SELECT t.task_id FROM tasks t WHERE t.event_id = e.event_id)
       END AS task_ids
  FROM events e
 WHERE e.state IN ('live', 'finalizing')
 ORDER BY e.event_id
''')
_LOCK_EVENT = text('SELECT state FROM events WHERE event_id = :event_id FOR KEY SHARE')
_SET_STATUS = text('''
    UPDATE ingress_runs SET status = :status, drained_at = :at
    WHERE ingress_run_id = :run AND ingress_id = :node AND owner_epoch = :epoch AND status <> 'drained'
    RETURNING ingress_run_id
''')


class IntegratedSubmissionRepository(SubmissionRepository):
    def __init__(self, owner: IngressOwnership) -> None:
        self._owner = owner

    async def insert_ingress_run(self, run: IngressRunModel, tx: Transaction) -> IngressRunModel:
        # Фіналізатор тримає FOR UPDATE. Після штатного рестарту він міг уже врахувати
        # попередній drained: новий запуск або видимий його бар'єру, або не відкривається.
        state = await tx.session.scalar(_LOCK_EVENT, {'event_id': run.event_id})
        if state == 'finished':
            raise CompetitionError(ReasonCode.EVENT_CLOSED, 'Подія вже має фінальний рейтинг')
        async with self._owner.write_transaction(run.ingress_id, tx):
            return await super().insert_ingress_run(run, tx)

    async def insert_submission(self, submission: SubmissionModel, tx: Transaction) -> tuple[SubmissionModel, bool]:
        async with self._owner.write_transaction(submission.ingress_id, tx):
            return await super().insert_submission(submission, tx)

    async def requeue_submission(self, submission_id: str, tx: Transaction) -> SubmissionModel | None:
        async with self._owner.write_transaction(self._owner.ingress_id, tx):
            return await super().requeue_submission(submission_id, tx)

    async def update_ingress_run_status(self, ingress_run_id: str, status: IngressStatus,
                                        drained_at: datetime | None, tx: Transaction) -> None:
        # Звірений запуск термінальний: пізній shutdown старого процесу не може повернути draining.
        updated = await tx.session.scalar(_SET_STATUS, {'run': ingress_run_id, 'node': self._owner.ingress_id,
                                                        'epoch': self._owner.epoch, 'status': status.value,
                                                        'at': drained_at})
        if updated is None:
            raise CompetitionError(ReasonCode.SERVICE_UNAVAILABLE, 'Запуск уже закритий або належить іншому вузлу')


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
        for event_id, state, start_at, end_at, drain_due, has_run, task_ids in rows:
            if state == 'live' or (drain_due and not has_run):
                try:
                    await self._tracker.ensure_run_for_event(event_id=event_id, ingress_id=self._ingress_id)
                except CompetitionError as exc:
                    if exc.reason_code != ReasonCode.EVENT_CLOSED:
                        raise
                    continue
            if state == 'finalizing' and drain_due:
                drained = await self._tracker.drain_event(event_id, window=(start_at, end_at), task_ids=task_ids)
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
