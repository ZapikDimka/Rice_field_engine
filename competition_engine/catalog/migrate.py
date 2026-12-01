"""Міграції каталогу. У спільній БД запускаються першими: на users/events/entries/tasks посилаються intake і scoring."""
import argparse
from hashlib import sha256
from pathlib import Path

from .db import connect

ROOT = Path(__file__).resolve().parents[2]


def migrate(tx, standalone=False):
    scripts = sorted((ROOT / 'db/migrations/catalog').glob('*.sql'))
    if standalone:
        scripts.append(ROOT / 'tests/profile/catalog_external.sql')  # підміна task_scores учасника 3
    tx.execute("SELECT pg_advisory_xact_lock(hashtext('rice.catalog.migrations'))")
    tx.execute('CREATE TABLE IF NOT EXISTS catalog_migrations (name text PRIMARY KEY, digest text NOT NULL)')
    for path in scripts:
        source = path.read_text(encoding='utf-8')
        digest = sha256(source.encode()).hexdigest()
        name = path.relative_to(ROOT).as_posix()
        row = tx.execute('SELECT digest FROM catalog_migrations WHERE name=%s', (name,)).fetchone()
        if row:
            if row[0] != digest:
                raise RuntimeError(f'Застосована міграція змінилася: {name}')
        else:
            tx.execute(source)
            tx.execute('INSERT INTO catalog_migrations VALUES (%s,%s)', (name, digest))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--standalone', action='store_true', help='Додати тестову таблицю task_scores у порожню БД')
    args = parser.parse_args()
    with connect() as tx:
        migrate(tx, args.standalone)
