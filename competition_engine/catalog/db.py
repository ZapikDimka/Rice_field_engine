"""Пул PostgreSQL каталогу. Окремий від scoring.db, щоб профіль catalog не залежав від коду колег."""
import os
import re
from functools import lru_cache

from psycopg_pool import ConnectionPool


def libpq_url(url: str) -> str:
    """Приймання задає DATABASE_URL у формі SQLAlchemy (postgresql+asyncpg://); psycopg приймає лише postgresql://."""
    return re.sub(r'^postgres(?:ql)?\+\w+://', 'postgresql://', url)


@lru_cache(maxsize=1)
def _pool():
    return ConnectionPool(libpq_url(os.environ['DATABASE_URL']), min_size=0,
                          max_size=int(os.getenv('DB_POOL_SIZE', '8')), timeout=5,
                          open=True, check=ConnectionPool.check_connection,
                          kwargs={'options': '-c timezone=UTC'})


def connect():
    """Транзакція: COMMIT при виході без винятку, ROLLBACK при винятку."""
    return _pool().connection()
