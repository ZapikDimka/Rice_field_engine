from __future__ import annotations

from competition_engine.contracts.enums import ReasonCode
from competition_engine.contracts.types import ReasonCode as CatalogReasonCode

# Both profiles' reason enums use the same wire strings as keys.
REASON_TO_HTTP_STATUS: dict[str, int] = {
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
HTTP_STATUS = REASON_TO_HTTP_STATUS


class CompetitionError(Exception):
    def __init__(self, reason_code: ReasonCode, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.message = message

    @property
    def status_code(self) -> int:
        return REASON_TO_HTTP_STATUS.get(self.reason_code, 500)


class DomainError(Exception):
    def __init__(self, reason_code: CatalogReasonCode, message: str) -> None:
        super().__init__(message)
        self.reason_code = CatalogReasonCode(reason_code)
        self.message = message

    @property
    def status(self) -> int:
        return HTTP_STATUS[self.reason_code]