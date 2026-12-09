import os
import re
from functools import lru_cache

from psycopg_pool import ConnectionPool
from redis import Redis


@lru_cache(maxsize=1)
def _pool():
    # У спільному профілі DATABASE_URL має форму SQLAlchemy (postgresql+asyncpg://); psycopg її не приймає.
    url = re.sub(r'^postgres(?:ql)?\+\w+://', 'postgresql://', os.environ['DATABASE_URL'])
    return ConnectionPool(url, min_size=0,
                          max_size=int(os.getenv('DB_POOL_SIZE', '8')), timeout=5,
                          open=True, check=ConnectionPool.check_connection,
                          kwargs={'options': '-c timezone=UTC'})


def connect():
    return _pool().connection()


def cache():
    return Redis.from_url(os.environ['REDIS_URL'], decode_responses=True,
                          socket_connect_timeout=0.3, socket_timeout=1)
