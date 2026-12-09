import argparse
from hashlib import sha256
from pathlib import Path

from .db import connect

ROOT = Path(__file__).resolve().parents[2]


def migrate(tx, standalone=False):
    scripts = sorted((ROOT / 'db/migrations/scoring').glob('*.sql'))
    if standalone:
        scripts[:0] = [ROOT / 'tests/profile/external.sql', ROOT / 'tests/profile/scoring_module_pins.sql']
    tx.execute("SELECT pg_advisory_xact_lock(hashtext('rice.scoring.migrations'))")
    tx.execute('CREATE TABLE IF NOT EXISTS scoring_migrations (name text PRIMARY KEY, digest text NOT NULL)')
    for path in scripts:
        source = path.read_text(encoding='utf-8')
        digest = sha256(source.encode()).hexdigest()
        name = path.relative_to(ROOT).as_posix()
        row = tx.execute('SELECT digest FROM scoring_migrations WHERE name=%s', (name,)).fetchone()
        if row:
            if row[0] != digest:
                raise RuntimeError(f'Застосована міграція змінилася: {name}')
        else:
            tx.execute(source)
            tx.execute('INSERT INTO scoring_migrations VALUES (%s,%s)', (name, digest))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--standalone', action='store_true', help='Створити зовнішні тестові таблиці у порожній БД')
    args = parser.parse_args()
    with connect() as tx:
        migrate(tx, args.standalone)
