"""CheckedFactSink приймання (async, SQLAlchemy) поверх незмінного ScoreLedger заліку (sync, psycopg-стиль).

Залік і статус спроби фіксуються однією транзакцією worker (архітектура, §3 п. 4): ScoreLedger виконує
свої запити на тому самому з'єднанні й у тому самому savepoint, що й VerificationWorker, а не у власному
пулі. Для цього синхронний код запускається через AsyncSession.run_sync, а тонка оболонка
_DriverTransaction надає ledger-у звичний виклик execute(sql, params) з плейсхолдерами %s.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from competition_engine.contracts import models as intake
from competition_engine.contracts import types as scoring
from competition_engine.contracts.async_transaction import Transaction
from competition_engine.scoring.ledger import ScoreLedger

_PLACEHOLDER = re.compile(r'%s')


def to_numeric_dollar(sql: str) -> str:
    """%s → $1, $2, … (asyncpg приймає лише нумеровані параметри; SQL ledger-а не містить інших %)."""
    counter = iter(range(1, 10_000))
    return _PLACEHOLDER.sub(lambda _: f'${next(counter)}', sql)


class _DriverTransaction:
    """Мінімальна частина psycopg.Connection, яку використовує ScoreLedger.apply_checked.

    execute() повертає CursorResult SQLAlchemy: fetchone()/fetchall() дають кортежоподібні Row.
    commit/rollback навмисно відсутні: транзакцією володіє worker (contracts/transaction.py).
    """

    def __init__(self, connection) -> None:
        self._connection = connection

    def execute(self, sql: str, params: Sequence[Any] = ()):
        return self._connection.exec_driver_sql(to_numeric_dollar(sql), tuple(params))


class LedgerFactSink:
    """checked_fact_sink профілю integrated; той самий score_ledger є progress_reader каталогу."""

    def __init__(self, score_ledger: ScoreLedger) -> None:
        self._ledger = score_ledger

    async def apply_checked(self, fact: intake.CheckedSubmission, tx: Transaction) -> intake.ApplyResult:
        checked = scoring.CheckedSubmission.model_validate(fact.model_dump())

        def apply(session) -> scoring.ApplyResult:
            return self._ledger.apply_checked(checked, _DriverTransaction(session.connection()))

        result = await tx.session.run_sync(apply)
        return intake.ApplyResult.model_validate(result.model_dump())
