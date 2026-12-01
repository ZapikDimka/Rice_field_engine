"""Пул PostgreSQL каталогу. Окремий від scoring.db, щоб профіль catalog не залежав від коду колег."""
import os
from functools import lru_cache

from psycopg_pool import ConnectionPool


@lru_cache(maxsize=1)
def _pool():
    return ConnectionPool(os.environ['DATABASE_URL'], min_size=0,
                          max_size=int(os.getenv('DB_POOL_SIZE', '8')), timeout=5,
                          open=True, check=ConnectionPool.check_connection,
                          kwargs={'options': '-c timezone=UTC'})


def connect():
    """Транзакція: COMMIT при виході без винятку, ROLLBACK при винятку."""
    return _pool().connection()
