"""Спільна предметна помилка: сервіс кидає reason_code, HTTP-шар перетворює її на ErrorResponse."""

from .types import ReasonCode

# Таблиця кодів з розділу 9 словника архітектури.
HTTP_STATUS: dict[ReasonCode, int] = {
    ReasonCode.UNAUTHENTICATED: 401,
    ReasonCode.FORBIDDEN: 403,
    ReasonCode.NOT_FOUND: 404,
    ReasonCode.EVENT_NOT_OPEN: 409,
    ReasonCode.EVENT_CLOSED: 409,
    ReasonCode.TASK_LOCKED: 409,
    ReasonCode.KEY_CONFLICT: 409,
    ReasonCode.REGISTRATION_CLOSED: 409,
    ReasonCode.INVALID_TRANSITION: 409,
    ReasonCode.INVALID_INPUT: 422,
    ReasonCode.INVALID_PREREQUISITE: 422,
    ReasonCode.QUOTA_EXCEEDED: 413,
    ReasonCode.SERVICE_UNAVAILABLE: 503,
}


class DomainError(Exception):
    def __init__(self, reason_code: ReasonCode, message: str):
        super().__init__(message)
        self.reason_code = ReasonCode(reason_code)
        self.message = message

    @property
    def status(self) -> int:
        return HTTP_STATUS[self.reason_code]
