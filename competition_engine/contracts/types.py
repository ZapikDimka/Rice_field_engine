from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    model_validator,
)


Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Count = Annotated[StrictInt, Field(ge=0)]
Positive = Annotated[StrictInt, Field(ge=1)]


def _wire_timestamp(value: object) -> object:
    if isinstance(value, datetime) or (isinstance(value, str) and value.endswith('Z')):
        return value
    raise ValueError('Час у JSON має бути в UTC з позначкою Z')


UtcTimestamp = Annotated[
    AwareDatetime,
    BeforeValidator(_wire_timestamp),
    AfterValidator(lambda value: value.astimezone(timezone.utc)),
]


class _Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class ScoringConfig(_Contract):
    first_points: Count
    base_points: Count
    decay: Count
    floor: Count

    @model_validator(mode='after')
    def _check_bounds(self) -> Self:
        if not self.floor <= self.base_points <= self.first_points:
            raise ValueError('Бали повинні задовольняти floor ≤ base_points ≤ first_points')
        return self


class CheckedSubmission(_Contract):
    event_id: Identifier
    task_id: Identifier
    entry_id: Identifier
    submission_id: Identifier
    ingress_id: Identifier
    received_at: UtcTimestamp
    correct: StrictBool


class ApplyResult(_Contract):
    new_solve: StrictBool
    winner_changed: StrictBool
    unique_solves: Count


class SolvedTaskSet(_Contract):
    event_id: Identifier
    entry_id: Identifier
    solved_tasks: list[Identifier]


class AccessStatus(StrEnum):
    OPEN = 'open'
    LOCKED = 'locked'


class TaskAccessContext(_Contract):
    event_id: Identifier
    task_id: Identifier
    entry_id: Identifier
    author_id: Identifier
    start_at: UtcTimestamp
    end_at: UtcTimestamp
    access_status: AccessStatus
    module_key: Identifier
    checker_type: Identifier
    checker_version: Identifier
    config_version: Positive


class SnapshotStatus(StrEnum):
    BUILDING = 'building'
    READY = 'ready'


class LeaderboardSnapshot(_Contract):
    snapshot_id: Identifier
    event_id: Identifier
    version: Positive
    built_at: UtcTimestamp
    final: StrictBool
    status: SnapshotStatus


class LeaderboardRow(_Contract):
    entry_id: Identifier
    display_name: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    points: Count
    firsts: Count
    solves: Count
    rank: Positive


class LeaderboardPage(_Contract):
    event_id: Identifier
    version: Positive
    built_at: UtcTimestamp
    final: StrictBool
    page: Positive
    page_size: Positive
    total_entries: Count
    rows: list[LeaderboardRow]


# ---------------------------------------------------------------------------
# Каталог і доступ (учасник 1). Дзеркало contracts/types.schema.json.
# ---------------------------------------------------------------------------

Title = Annotated[str, StringConstraints(min_length=1, max_length=200)]
TimezoneName = Annotated[str, StringConstraints(min_length=1)]


class EventMode(StrEnum):
    INDIVIDUAL = 'individual'
    TEAM = 'team'


class EntryKind(StrEnum):
    INDIVIDUAL = 'individual'
    TEAM = 'team'


class EventState(StrEnum):
    DRAFT = 'draft'
    SCHEDULED = 'scheduled'
    LIVE = 'live'
    FINALIZING = 'finalizing'
    FINISHED = 'finished'


class UnlockRule(StrEnum):
    AT_START = 'at_start'
    AFTER_SOLVE = 'after_solve'
    AT_TIME = 'at_time'


class ReasonCode(StrEnum):
    UNAUTHENTICATED = 'unauthenticated'
    FORBIDDEN = 'forbidden'
    NOT_FOUND = 'not_found'
    EVENT_NOT_OPEN = 'event_not_open'
    EVENT_CLOSED = 'event_closed'
    TASK_LOCKED = 'task_locked'
    KEY_CONFLICT = 'key_conflict'
    INVALID_INPUT = 'invalid_input'
    SERVICE_UNAVAILABLE = 'service_unavailable'
    REGISTRATION_CLOSED = 'registration_closed'
    INVALID_PREREQUISITE = 'invalid_prerequisite'
    INVALID_TRANSITION = 'invalid_transition'
    QUOTA_EXCEEDED = 'quota_exceeded'


class RegistrationAction(StrEnum):
    INDIVIDUAL = 'individual'
    CREATE_TEAM = 'create_team'
    JOIN_TEAM = 'join_team'


class AttachmentStatus(StrEnum):
    STAGED = 'staged'
    READY = 'ready'
    FAILED = 'failed'


class AccountRole(StrEnum):
    ORGANIZER = 'organizer'
    PARTICIPANT = 'participant'


class AuditAction(StrEnum):
    EVENT_CREATED = 'event_created'
    EVENT_PUBLISHED = 'event_published'
    EVENT_EDITED = 'event_edited'
    TASK_SAVED = 'task_saved'
    ATTACHMENT_SAVED = 'attachment_saved'
    TEAM_JOINED = 'team_joined'
    ATTEMPT_REQUEUED = 'attempt_requeued'
    EVENT_FINALIZED = 'event_finalized'


class LoginRequest(_Contract):
    login: Title
    password: Annotated[str, StringConstraints(min_length=1)]


class SessionView(_Contract):
    user_id: Identifier
    public_name: Title
    role: AccountRole
    timezone: TimezoneName


class ZoneUpdate(_Contract):
    timezone: TimezoneName


class EventCreate(_Contract):
    title: Title
    description: str
    timezone: TimezoneName
    start_at: UtcTimestamp
    end_at: UtcTimestamp
    mode: EventMode
    module_key: Identifier


class EventEdit(_Contract):
    title: Title | None = None
    description: str | None = None
    timezone: TimezoneName | None = None
    start_at: UtcTimestamp | None = None
    end_at: UtcTimestamp | None = None
    mode: EventMode | None = None
    module_key: Identifier | None = None

    @model_validator(mode='after')
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError('Потрібне хоча б одне поле')
        for name in self.model_fields_set:
            if getattr(self, name) is None:
                raise ValueError(f'Поле {name} не може бути null')
        return self


class EventView(_Contract):
    event_id: Identifier
    title: Title
    description: str
    start_at: UtcTimestamp
    end_at: UtcTimestamp
    timezone: TimezoneName
    mode: EventMode
    state: EventState
    module_key: Identifier
    config_version: Positive
    module_version: Identifier


class Events(_Contract):
    items: list[EventView]


class TrackInput(_Contract):
    title: Title


class TrackView(_Contract):
    track_id: Identifier
    event_id: Identifier
    title: Title


class CheckerInput(_Contract):
    expected_answer: Annotated[str, StringConstraints(min_length=1)]
    absolute_tolerance: str | None = None


def _check_unlock_fields(rule: 'UnlockRule', opens_at, prerequisite_task_id) -> None:
    """Однакове правило полів відкриття для TaskWrite і карток (див. allOf у схемі)."""
    if rule == UnlockRule.AT_START and (opens_at is not None or prerequisite_task_id is not None):
        raise ValueError('at_start не має opens_at і prerequisite_task_id')
    if rule == UnlockRule.AT_TIME and (opens_at is None or prerequisite_task_id is not None):
        raise ValueError('at_time потребує opens_at і не має prerequisite_task_id')
    if rule == UnlockRule.AFTER_SOLVE and (prerequisite_task_id is None or opens_at is not None):
        raise ValueError('after_solve потребує prerequisite_task_id і не має opens_at')


class TaskWrite(_Contract):
    track_id: Identifier
    title: Title
    statement: str
    checker_type: Identifier
    checker_version: Identifier
    checker_config: CheckerInput
    scoring_config: ScoringConfig
    unlock_rule: UnlockRule
    opens_at: UtcTimestamp | None = None
    prerequisite_task_id: Identifier | None = None

    @model_validator(mode='after')
    def _unlock_fields(self) -> Self:
        _check_unlock_fields(self.unlock_rule, self.opens_at, self.prerequisite_task_id)
        return self


class TaskTextEdit(_Contract):
    title: Title | None = None
    statement: str | None = None

    @model_validator(mode='after')
    def _not_empty(self) -> Self:
        if not self.model_fields_set or any(getattr(self, n) is None for n in self.model_fields_set):
            raise ValueError('Потрібне title та/або statement без null')
        return self


class ModuleView(_Contract):
    module_key: Identifier
    version: Identifier
    checker_types: list[Identifier]
    config_schema: dict


class Modules(_Contract):
    items: list[ModuleView]


class EntryRequest(_Contract):
    action: RegistrationAction
    display_name: Title | None = None
    invite_code: Annotated[str, StringConstraints(min_length=1)] | None = None

    @model_validator(mode='after')
    def _action_fields(self) -> Self:
        if self.action == RegistrationAction.CREATE_TEAM and self.display_name is None:
            raise ValueError('create_team потребує display_name')
        if self.action == RegistrationAction.JOIN_TEAM and self.invite_code is None:
            raise ValueError('join_team потребує invite_code')
        return self


class EntryView(_Contract):
    entry_id: Identifier
    event_id: Identifier
    kind: EntryKind
    display_name: Title


class EntryRegistration(_Contract):
    entry: EntryView
    invite_code: str | None = None


class AttachmentView(_Contract):
    attachment_id: Identifier
    file_name: Title
    size_bytes: Count


class AttachmentLink(_Contract):
    download_url: str
    expires_at: UtcTimestamp


class TaskCard(_Contract):
    event_id: Identifier
    task_id: Identifier
    title: Title
    unlock_rule: UnlockRule
    opens_at: UtcTimestamp | None = None
    prerequisite_task_id: Identifier | None = None
    access_status: AccessStatus
    unique_solves: Count
    ordinary_value: Count


class TaskCards(_Contract):
    items: list[TaskCard]


class TaskDetail(_Contract):
    """Для закритого завдання statement і attachments відсутні (серіалізувати з exclude_none)."""
    card: TaskCard
    statement: str | None = None
    attachments: list[AttachmentView] | None = None
    is_solved: StrictBool

    @model_validator(mode='after')
    def _locked_hides_content(self) -> Self:
        if self.card.access_status == AccessStatus.LOCKED and (self.statement is not None or self.attachments is not None):
            raise ValueError('Закрите завдання не розкриває умову та файли')
        return self


class TaskAdminView(_Contract):
    task_id: Identifier
    event_id: Identifier
    track_id: Identifier
    title: Title
    statement: str
    unlock_rule: UnlockRule
    opens_at: UtcTimestamp | None = None
    prerequisite_task_id: Identifier | None = None
    checker_type: Identifier
    checker_version: Identifier
    scoring_config: ScoringConfig


class HealthView(_Contract):
    status: str


class ErrorResponse(_Contract):
    reason_code: ReasonCode
    message: str
    request_id: Identifier


class PreparedCtfAnswer(_Contract):
    checker_type: Literal['exact_flag_v1']
    checker_version: Identifier
    key_version: Identifier
    digest: str


class PreparedNumericAnswer(_Contract):
    checker_type: Literal['numeric_v1']
    checker_version: Identifier
    value: str


class CtfTaskConfig(_Contract):
    """Приватна конфігурація CTF; еталонний відбиток не потрапляє у відповіді API."""
    task_id: Identifier
    module_key: Identifier
    module_version: Identifier
    checker_type: Literal['exact_flag_v1']
    checker_version: Identifier
    config_version: Positive
    reference_digest: str
    key_version: Identifier
    scoring_config: ScoringConfig


class NumericTaskConfig(_Contract):
    """Приватні параметри числової перевірки; у відповіді каталогу вони не входять."""
    task_id: Identifier
    module_key: Identifier
    module_version: Identifier
    checker_type: Literal['numeric_v1']
    checker_version: Identifier
    config_version: Positive
    expected_value: str
    absolute_tolerance: str
    scoring_config: ScoringConfig


PreparedAnswer = Annotated[PreparedCtfAnswer | PreparedNumericAnswer, Field(discriminator='checker_type')]
StoredTaskConfig = Annotated[CtfTaskConfig | NumericTaskConfig, Field(discriminator='checker_type')]
