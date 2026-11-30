from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Self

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
