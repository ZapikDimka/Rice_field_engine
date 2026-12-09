"""Міграції спільної БД профілю integrated у порядку залежностей FK.

catalog (users, events, entries, tasks) → intake (ingress_runs, submissions) → scoring (solves, task_scores,
знімки) → db/migrations/integrated (зв'язки між таблицями різних власників).

Кожен модуль веде власний облік застосованого (catalog_migrations, schema_migrations_intake,
scoring_migrations); останній крок — у integrated_migrations. Тестові підміни зовнішніх таблиць
(--standalone) тут не застосовуються. Увесь прогін серіалізує сесійний advisory lock, тож паралельний
повторний запуск лише дочекається першого.

Запуск: python -m competition_engine.integrated.migrate
"""
from __future__ import annotations

import asyncio
import logging
from hashlib import sha256
from pathlib import Path

from competition_engine.catalog import migrate as catalog_migrate
from competition_engine.catalog.db import connect as catalog_connect
from competition_engine.config import get_settings
from competition_engine.intake.db import DatabaseManager
from competition_engine.scoring import migrate as scoring_migrate
from competition_engine.scoring.db import connect as scoring_connect

ROOT = Path(__file__).resolve().parents[2]
log = logging.getLogger('competition.integrated.migrate')


def migrate_integrated(tx) -> list[str]:
    applied = []
    tx.execute("SELECT pg_advisory_xact_lock(hashtext('rice.integrated.migrations'))")
    tx.execute('CREATE TABLE IF NOT EXISTS integrated_migrations (name text PRIMARY KEY, digest text NOT NULL)')
    for path in sorted((ROOT / 'db/migrations/integrated').glob('*.sql')):
        source = path.read_text(encoding='utf-8')
        digest = sha256(source.encode()).hexdigest()
        name = path.relative_to(ROOT).as_posix()
        row = tx.execute('SELECT digest FROM integrated_migrations WHERE name=%s', (name,)).fetchone()
        if row:
            if row[0] != digest:
                raise RuntimeError(f'Застосована міграція змінилася: {name}')
            continue
        tx.execute(source)
        tx.execute('INSERT INTO integrated_migrations VALUES (%s,%s)', (name, digest))
        applied.append(name)
    return applied


async def _intake() -> list[str]:
    db = DatabaseManager(settings=get_settings())
    try:
        return await db.apply_migrations(ROOT / 'db/migrations/intake')
    finally:
        await db.dispose()


def run() -> None:
    settings = get_settings()
    if settings.deployment_profile != 'integrated':
        raise SystemExit('Міграції спільної БД виконуються лише з DEPLOYMENT_PROFILE=integrated')
    # Окреме з'єднання тримає блокування всього прогону: кроки виконуються в різних транзакціях і пулах.
    with catalog_connect() as guard:
        guard.execute("SELECT pg_advisory_lock(hashtext('rice.integrated.migrate-all'))")
        guard.commit()
        try:
            with catalog_connect() as tx:
                catalog_migrate.migrate(tx)
            log.info('catalog: готово')
            log.info('intake: %s', asyncio.run(_intake()) or 'без змін')
            with scoring_connect() as tx:
                scoring_migrate.migrate(tx)
            log.info('scoring: готово')
            with catalog_connect() as tx:
                log.info('integrated: %s', migrate_integrated(tx) or 'без змін')
        finally:
            guard.execute("SELECT pg_advisory_unlock(hashtext('rice.integrated.migrate-all'))")


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')
    run()
