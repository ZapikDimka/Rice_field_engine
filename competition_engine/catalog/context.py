"""request_id поточного HTTP-звернення для журналу аудиту (сигнатури сервісів зі словника не змінюємо)."""
from contextvars import ContextVar
from uuid import uuid4

_request_id: ContextVar[str | None] = ContextVar('request_id', default=None)


def set_request_id(value: str | None) -> str:
    value = value if value and 0 < len(value) <= 128 else uuid4().hex
    _request_id.set(value)
    return value


def current_request_id() -> str:
    return _request_id.get() or 'internal'
