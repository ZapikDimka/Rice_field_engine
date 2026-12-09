"""Доказ володіння INGRESS_ID та транзакційна звірка після аварії (лише integrated)."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from competition_engine.contracts.async_transaction import Transaction
from competition_engine.contracts.enums import ReasonCode
from competition_engine.contracts.errors import CompetitionError
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.ingress import IngressTracker

log = logging.getLogger('competition.integrated.recovery')

_LOCK = text("SELECT pg_try_advisory_lock(hashtextextended('rice.ingress:' || :node, 0))")
_NEXT = text('''
    INSERT INTO ingress_owners (ingress_id, epoch) VALUES (:node, 1)
    ON CONFLICT (ingress_id) DO UPDATE SET epoch = ingress_owners.epoch + 1 RETURNING epoch
''')
_RECOVER = text('''
    UPDATE ingress_runs SET status = 'drained', drained_at = clock_timestamp(), recovered_by_epoch = :epoch
    WHERE ingress_id = :node AND owner_epoch = :predecessor AND status IN ('accepting', 'draining')
''')
_REOPEN = text('''
    SELECT e.event_id FROM events e
    WHERE e.state IN ('scheduled', 'live', 'finalizing') AND e.end_at > clock_timestamp()
      AND EXISTS (SELECT FROM ingress_runs r WHERE r.event_id = e.event_id AND r.ingress_id = :node)
    ORDER BY e.event_id
''')
_BIND = text('''
    SELECT set_config('rice.ingress_epoch', CAST(epoch AS text), true) FROM ingress_owners
    WHERE ingress_id = :node AND epoch = :epoch FOR SHARE
''')


class IngressOwnership:
    def __init__(self, db: DatabaseManager, ingress_id: str) -> None:
        self._db = db
        self.ingress_id = ingress_id
        self._epoch: int | None = None

    @property
    def epoch(self) -> int:
        if self._epoch is None:
            raise CompetitionError(ReasonCode.SERVICE_UNAVAILABLE, 'Вузол ще не набув права приймання')
        return self._epoch

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        # Та сама фізична сесія доводить відсутність іншого власника, змінює epoch та звіряє
        # попередника. Підміна її з’єднанням з пулу між цими кроками була б небезпечною.
        async with self._db.engine.connect() as guard:
            try:
                async with guard.begin():
                    if not await guard.scalar(_LOCK, {'node': self.ingress_id}):
                        raise RuntimeError(f'Вузол {self.ingress_id} вже має активного власника')
                    epoch = (await guard.execute(_NEXT, {'node': self.ingress_id})).scalar_one()
                    recovered = await guard.execute(_RECOVER, {'node': self.ingress_id, 'epoch': epoch,
                                                              'predecessor': epoch - 1})
                self._epoch = epoch
                log.info('Вузол %s: покоління %s, звірено запусків: %s', self.ingress_id, epoch, recovered.rowcount)
                try:
                    yield
                finally:
                    self._epoch = None
            finally:
                # Не повертати сесію із сесійним блокуванням у пул навіть у разі скасування.
                await guard.invalidate()

    async def reopen_before_serving(self, tracker: IngressTracker) -> None:
        # Для нової події без запусків вузол і так відсутній у бар’єрі. Але старий drained
        # вже задовольняє бар’єр: наступник мусить зареєструватись ДО першого received_at,
        # а не покладатися на черговий такт годинника після старту HTTP.
        async with self._db.transaction() as tx:
            events = (await tx.session.scalars(_REOPEN, {'node': self.ingress_id})).all()
        for event_id in events:
            try:
                await tracker.ensure_run_for_event(event_id, self.ingress_id)
            except CompetitionError as exc:
                if exc.reason_code != ReasonCode.EVENT_CLOSED:
                    raise

    @asynccontextmanager
    async def write_transaction(self, ingress_id: str, tx: Transaction) -> AsyncIterator[None]:
        if ingress_id != self.ingress_id:
            raise CompetitionError(ReasonCode.SERVICE_UNAVAILABLE, 'Вузол не може писати від імені іншого вузла')
        # Токен задає процес, а не клієнт. Спільне блокування до COMMIT/ROLLBACK не дає
        # наступнику оголосити звірку завершеною, доки пише попередник (включно з requeue).
        if await tx.session.scalar(_BIND, {'node': ingress_id, 'epoch': self.epoch}) is None:
            raise CompetitionError(ReasonCode.SERVICE_UNAVAILABLE, 'Право приймання перейшло до іншого процесу')
        try:
            yield
        except DBAPIError as exc:
            if getattr(exc.orig, 'sqlstate', None) != 'PIR01':
                raise
            raise CompetitionError(ReasonCode.SERVICE_UNAVAILABLE, 'Запуск приймання вже не належить вузлу') from exc
