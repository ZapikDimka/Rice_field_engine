from functools import lru_cache

from . import db
from .snapshot_store import ORDERED_ROWS, find_snapshot

# Старі версії залишаються доступними з БД без необмеженого зростання Redis.
CACHE_TTL_SECONDS = 300
_BATCH_PAGES = 32


@lru_cache(maxsize=1)
def client():
    return db.cache()


def latest_key(event_id: str) -> str:
    return f'competition:leaderboard:{event_id}:latest'


def page_key(event_id: str, version: int, page: int) -> str:
    return f'competition:leaderboard:{event_id}:v:{version}:p:{page}'


# Перевірка всіх ключів і встановлення latest неподільні навіть щодо FLUSH/витіснення.
# CAS також відкидає запізнілу мережеву команду після тайм-ауту видавця.
_PROMOTE = '''
local old = redis.call('GET', KEYS[1]) or ''
if old ~= ARGV[1] then return 0 end
for n = 1, tonumber(ARGV[3]) do
    if redis.call('EXISTS', ARGV[4] .. n) == 0 then return 0 end
end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[5])
return 1
'''


def restore_latest(redis, event_id: str, page: int = 1) -> None:
    """Копіювати лише поточну готову версію, у тому числі після втрати всього кешу."""
    with db.connect() as tx:
        # Другий замок береться вже ПІСЛЯ commit знімка. Старий виклик, що спізнився,
        # перечитає durable latest, навіть якщо з Redis тим часом видалено покажчик.
        tx.execute('SELECT event_id FROM events WHERE event_id = %s FOR NO KEY UPDATE', (event_id,))
        stored = find_snapshot(tx, event_id)
        if stored is None:
            return
        version = stored.snapshot.version
        latest = latest_key(event_id)
        old = redis.get(latest)
        if old == str(version) and redis.exists(page_key(event_id, version, min(page, stored.pages))):
            return
        with tx.cursor(name='snapshot_pages') as cur, redis.pipeline(transaction=False) as batch:
            cur.execute(ORDERED_ROWS, (stored.snapshot.snapshot_id,))
            for n in range(1, stored.pages + 1):
                data = stored.page(n, cur.fetchmany(stored.page_size))
                batch.set(page_key(event_id, version, n), data.model_dump_json(), ex=CACHE_TTL_SECONDS)
                if n % _BATCH_PAGES == 0 or n == stored.pages:
                    batch.execute()
        prefix = f'competition:leaderboard:{event_id}:v:{version}:p:'
        redis.eval(_PROMOTE, 1, latest, old or '', version, stored.pages, prefix, CACHE_TTL_SECONDS)
