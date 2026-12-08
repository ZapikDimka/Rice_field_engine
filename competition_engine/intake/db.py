from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from competition_engine.config import Settings, get_settings


class SqlAlchemyTransaction:
    """
    Реалізація контракту Transaction поверх AsyncSession.
    Worker передає цей об'єкт у CheckedFactSink.apply_checked(fact, tx),
    при цьому commit() викликає виключно власник транзакції.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @property
    def session(self) -> AsyncSession:
        return self._session

    async def commit(self) -> None:
        await self._session.commit()

    async def rollback(self) -> None:
        await self._session.rollback()


class DatabaseManager:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.engine: AsyncEngine = create_async_engine(
            self.settings.database_url,
            pool_size=self.settings.db_pool_size,
            max_overflow=max(5, self.settings.db_pool_size // 2),
            pool_pre_ping=True,
        )
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[SqlAlchemyTransaction]:
        async with self.session_factory() as session:
            tx = SqlAlchemyTransaction(session)
            try:
                yield tx
                if session.in_transaction():
                    await tx.commit()
            except Exception:
                if session.in_transaction():
                    await tx.rollback()
                raise

    async def check_connectivity(self) -> bool:
        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def apply_migrations(self, migrations_dir: str | Path = "db/migrations/intake") -> list[str]:
        path = Path(migrations_dir)
        sql_files = sorted(path.glob("*.sql"))
        applied: list[str] = []

        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations_intake (
                        filename TEXT PRIMARY KEY,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
            )

            for sql_file in sql_files:
                res = await conn.execute(
                    text("SELECT 1 FROM schema_migrations_intake WHERE filename = :fn"),
                    {"fn": sql_file.name},
                )
                if res.scalar_one_or_none() is not None:
                    continue

                raw_sql = sql_file.read_text(encoding="utf-8")
                # Розбиваємо на окремі SQL-вирази для asyncpg
                statements = [stmt.strip() for stmt in raw_sql.split(";") if stmt.strip()]
                for stmt in statements:
                    await conn.execute(text(stmt))

                await conn.execute(
                    text("INSERT INTO schema_migrations_intake (filename) VALUES (:fn)"),
                    {"fn": sql_file.name},
                )
                applied.append(sql_file.name)

        return applied

    async def dispose(self) -> None:
        await self.engine.dispose()