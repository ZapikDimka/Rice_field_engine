from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class Transaction(Protocol):
    """
    Спільний тип одиниці роботи (Unit of Work).
    SQL-сесію передає власник транзакції.
    Обробник заліку (CheckedFactSink) не викликає commit().
    """

    @property
    def session(self) -> Any:
        ...

    async def commit(self) -> None:
        ...

    async def rollback(self) -> None:
        ...
