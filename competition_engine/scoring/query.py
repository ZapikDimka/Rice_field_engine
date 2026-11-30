import os
from threading import Lock

from pydantic import ValidationError
from redis.exceptions import RedisError

from competition_engine.contracts.types import LeaderboardPage
from . import db, snapshot_cache
from .snapshot_store import SnapshotNotFound, find_snapshot, read_page


def _cached_page(raw, event_id, page, version) -> LeaderboardPage | None:
    if raw is not None:
        try:
            value = LeaderboardPage.model_validate_json(raw)
        except ValidationError:
            return None
        if (value.event_id, value.page, value.version) == (event_id, page, version):
            return value
    return None


class LeaderboardReader:
    def __init__(self):
        mode = os.getenv('LEADERBOARD_READ_MODE', 'redis')
        if mode not in ('redis', 'postgres'):
            raise ValueError('LEADERBOARD_READ_MODE має бути redis або postgres')
        self._use_cache = mode == 'redis'
        self._lock = Lock()
        self._hits = self._misses = 0

    def metrics(self) -> dict[str, int]:
        with self._lock:
            return {'competition_snapshot_cache_hits_total': self._hits,
                    'competition_snapshot_cache_misses_total': self._misses}

    def _hit(self, value: LeaderboardPage) -> LeaderboardPage:
        with self._lock:
            self._hits += 1
        return value

    def get_page(self, event_id: str, page: int = 1, version: int | None = None) -> LeaderboardPage:
        if page < 1 or (version is not None and version < 1):
            raise ValueError('Номер сторінки і версія мають бути додатними')
        redis = snapshot_cache.client() if self._use_cache else None
        if redis is not None and version is not None:
            # Незмінний опублікований ключ — гарячий шлях P3 без з’єднання з PostgreSQL.
            try:
                value = _cached_page(redis.get(snapshot_cache.page_key(event_id, version, page)),
                                     event_id, page, version)
                if value is not None:
                    return self._hit(value)
            except RedisError:
                redis = None

        with db.connect() as tx:
            # Після збою між COMMIT і Redis навіть синтаксично коректний latest може
            # бути старим. Для незакріпленого запиту звіряємо тільки метадані БД.
            stored = find_snapshot(tx, event_id, version)
            if stored is None:
                message = ('Для події ще немає готового знімка' if version is None
                           else 'Запитану версію рейтингу не знайдено')
                raise SnapshotNotFound(message)
            selected = stored.snapshot.version
            key = snapshot_cache.page_key(event_id, selected, page)
            if redis is not None and version is None:
                try:
                    tip, raw = redis.mget(snapshot_cache.latest_key(event_id), key)
                    value = _cached_page(raw, event_id, page, selected) if tip == str(selected) else None
                    if value is not None:
                        return self._hit(value)
                except RedisError:
                    redis = None
            result = read_page(tx, stored, page)
        with self._lock:
            self._misses += 1
        if redis is not None:
            try:
                # Поза діапазоном повертаємо порожній список без необмеженого запису ключів.
                if page <= stored.pages:
                    redis.set(key, result.model_dump_json(), ex=snapshot_cache.CACHE_TTL_SECONDS)
                snapshot_cache.restore_latest(redis, event_id, page)
            except RedisError:
                pass
        return result
