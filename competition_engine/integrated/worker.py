"""Точка входу worker профілю integrated: справжній еталон каталогу та залік ScoreLedger.

Запуск: python -m competition_engine.integrated.worker
VerificationWorker учасника 2 не змінюється; тестові двійники (tests/doubles.py) тут не імпортуються.
Міграції застосовує сервіс migrate (integrated/migrate.py).
"""
from __future__ import annotations

import asyncio
import logging
import signal

from competition_engine.catalog.intake_bridge import AsyncTaskConfigReader
from competition_engine.config import get_settings
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.repository import SubmissionRepository
from competition_engine.intake.worker import VerificationWorker
from competition_engine.modules.ctf.checker import ExactFlagChecker
from competition_engine.modules.ctf.module import CtfModule
from competition_engine.scoring.ledger import ScoreLedger
from .scoring_sink import LedgerFactSink

log = logging.getLogger('competition.integrated.worker')


async def main() -> None:
    settings = get_settings()
    if settings.deployment_profile != 'integrated':
        raise RuntimeError('competition_engine.integrated.worker потребує DEPLOYMENT_PROFILE=integrated')
    db = DatabaseManager(settings=settings)
    score_ledger = ScoreLedger()
    verification_worker = VerificationWorker(
        db_manager=db,
        task_config_reader=AsyncTaskConfigReader(),
        checked_fact_sink=LedgerFactSink(score_ledger),
        repo=SubmissionRepository(),
        module=CtfModule(checker=ExactFlagChecker(settings=settings)),
        settings=settings,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    log.info('VerificationWorker (integrated, batch_size=%s)', settings.worker_batch_size)
    try:
        await verification_worker.run_forever(stop_event=stop_event, poll_interval_seconds=0.05)
    finally:
        await db.dispose()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')
    asyncio.run(main())
