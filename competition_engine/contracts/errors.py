from __future__ import annotations

from competition_engine.contracts.enums import ReasonCode

REASON_TO_HTTP_STATUS: dict[ReasonCode, int] = {
    ReasonCode.UNAUTHENTICATED: 401,
    ReasonCode.FORBIDDEN: 403,
    ReasonCode.NOT_FOUND: 404,
    ReasonCode.EVENT_NOT_OPEN: 409,
    ReasonCode.EVENT_CLOSED: 409,
    ReasonCode.TASK_LOCKED: 409,
    ReasonCode.KEY_CONFLICT: 409,
    ReasonCode.REGISTRATION_CLOSED: 409,
    ReasonCode.INVALID_TRANSITION: 409,
    ReasonCode.QUOTA_EXCEEDED: 413,
    ReasonCode.INVALID_INPUT: 422,
    ReasonCode.INVALID_PREREQUISITE: 422,
    ReasonCode.SERVICE_UNAVAILABLE: 503,
}


class CompetitionError(Exception):
    def __init__(self, reason_code: ReasonCode, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.message = message

    @property
    def status_code(self) -> int:
        return REASON_TO_HTTP_STATUS.get(self.reason_code, 500)