from __future__ import annotations

import asyncio
import logging
import signal

from competition_engine.config import get_settings
from competition_engine.intake.db import DatabaseManager
from competition_engine.intake.repository import SubmissionRepository
from competition_engine.intake.worker import VerificationWorker
from competition_engine.modules.ctf.checker import ExactFlagChecker
from competition_engine.modules.ctf.module import CtfModule
from tests.doubles import (
    FixtureProgressReader,
    FixtureTaskConfigReader,
    RecordingFactSink,
    load_fixture_data,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)sZ [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("intake.worker")


async def main() -> None:
    settings = get_settings()
    db = DatabaseManager(settings=settings)
    await db.apply_migrations("db/migrations/intake")

    fixture = load_fixture_data()
    progress = FixtureProgressReader()
    if settings.deployment_profile == "integrated":
        # Закріплений еталон із tasks.checker_config_private каталогу (частина 1).
        from competition_engine.catalog.intake_bridge import AsyncTaskConfigReader

        config_reader = AsyncTaskConfigReader()
    else:
        config_reader = FixtureTaskConfigReader(
            fixture=fixture,
            hmac_key=settings.flag_hmac_key,
            key_version=settings.flag_hmac_key_version,
        )
    fact_sink = RecordingFactSink(progress_reader=progress)
    checker = ExactFlagChecker(settings=settings)
    module = CtfModule(checker=checker)
    repo = SubmissionRepository()

    worker = VerificationWorker(
        db_manager=db,
        task_config_reader=config_reader,
        checked_fact_sink=fact_sink,
        repo=repo,
        module=module,
        settings=settings,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info(
        "Starting VerificationWorker (profile=%s, batch_size=%s)",
        settings.deployment_profile,
        settings.worker_batch_size,
    )
    try:
        await worker.run_forever(stop_event=stop_event, poll_interval_seconds=0.05)
    finally:
        logger.info("Shutting down VerificationWorker...")
        await db.dispose()


if __name__ == "__main__":
    asyncio.run(main())