from __future__ import annotations

from enum import Enum


class EventMode(str, Enum):
    INDIVIDUAL = "individual"
    TEAM = "team"


class EntryKind(str, Enum):
    INDIVIDUAL = "individual"
    TEAM = "team"


class EventState(str, Enum):
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    LIVE = "live"
    FINALIZING = "finalizing"
    FINISHED = "finished"


class UnlockRule(str, Enum):
    AT_START = "at_start"
    AFTER_SOLVE = "after_solve"
    AT_TIME = "at_time"


class SubmissionStatus(str, Enum):
    PENDING = "pending"
    INCORRECT = "incorrect"
    CORRECT = "correct"
    ALREADY_SOLVED = "already_solved"
    PROCESSING_ERROR = "processing_error"


class ReasonCode(str, Enum):
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    EVENT_NOT_OPEN = "event_not_open"
    EVENT_CLOSED = "event_closed"
    TASK_LOCKED = "task_locked"
    KEY_CONFLICT = "key_conflict"
    INVALID_INPUT = "invalid_input"
    SERVICE_UNAVAILABLE = "service_unavailable"
    REGISTRATION_CLOSED = "registration_closed"
    INVALID_PREREQUISITE = "invalid_prerequisite"
    INVALID_TRANSITION = "invalid_transition"
    QUOTA_EXCEEDED = "quota_exceeded"


class RegistrationAction(str, Enum):
    INDIVIDUAL = "individual"
    CREATE_TEAM = "create_team"
    JOIN_TEAM = "join_team"


class AttachmentStatus(str, Enum):
    STAGED = "staged"
    READY = "ready"
    FAILED = "failed"


class SnapshotStatus(str, Enum):
    BUILDING = "building"
    READY = "ready"


class AccessStatus(str, Enum):
    OPEN = "open"
    LOCKED = "locked"


class IngressStatus(str, Enum):
    ACCEPTING = "accepting"
    DRAINING = "draining"
    DRAINED = "drained"


class AccountRole(str, Enum):
    ORGANIZER = "organizer"
    PARTICIPANT = "participant"


class AuditAction(str, Enum):
    EVENT_CREATED = "event_created"
    EVENT_PUBLISHED = "event_published"
    EVENT_EDITED = "event_edited"
    TASK_SAVED = "task_saved"
    ATTACHMENT_SAVED = "attachment_saved"
    TEAM_JOINED = "team_joined"
    ATTEMPT_REQUEUED = "attempt_requeued"
    EVENT_FINALIZED = "event_finalized"