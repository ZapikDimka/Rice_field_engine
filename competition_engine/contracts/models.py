from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from competition_engine.contracts.enums import (
    AccessStatus,
    AccountRole,
    IngressStatus,
    ReasonCode,
    SubmissionStatus,
)


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_utc_z(value: datetime) -> str:
    dt = ensure_utc(value)
    return dt.isoformat().replace("+00:00", "Z")


class ContractModel(BaseModel):
    model_config = ConfigDict(
        frozen=False,
        populate_by_name=True,
        extra="forbid",
    )


class ScoringConfig(ContractModel):
    first_points: int = Field(ge=0)
    base_points: int = Field(ge=0)
    decay: int = Field(ge=0)
    floor: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_bounds(self) -> ScoringConfig:
        if self.floor > self.base_points:
            raise ValueError("floor must be <= base_points")
        if self.first_points < self.base_points:
            raise ValueError("first_points must be >= base_points")
        return self


class SessionView(ContractModel):
    user_id: str
    public_name: str
    role: AccountRole
    timezone: str


class TaskAccessContext(ContractModel):
    event_id: str
    task_id: str
    entry_id: str
    author_id: str
    start_at: datetime
    end_at: datetime
    access_status: AccessStatus
    module_key: str
    checker_type: str
    checker_version: str
    config_version: int = Field(ge=1)

    @field_validator("start_at", "end_at", mode="after")
    @classmethod
    def _normalize_dt(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @field_serializer("start_at", "end_at")
    def _serialize_dt(self, v: datetime) -> str:
        return format_utc_z(v)


class SolvedTaskSet(ContractModel):
    event_id: str
    entry_id: str
    solved_tasks: list[str]


class SubmissionCreate(ContractModel):
    answer: str


class SubmissionReceipt(ContractModel):
    id: str
    received_at: datetime
    status: SubmissionStatus
    status_url: str

    @field_validator("received_at", mode="after")
    @classmethod
    def _normalize_dt(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @field_serializer("received_at")
    def _serialize_dt(self, v: datetime) -> str:
        return format_utc_z(v)


class SubmissionView(ContractModel):
    id: str
    task_id: str
    entry_id: str
    author_id: str
    received_at: datetime
    status: SubmissionStatus

    @field_validator("received_at", mode="after")
    @classmethod
    def _normalize_dt(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @field_serializer("received_at")
    def _serialize_dt(self, v: datetime) -> str:
        return format_utc_z(v)


class MySubmissions(ContractModel):
    items: list[SubmissionView]


class EventMonitor(ContractModel):
    event_id: str
    pending_count: int = Field(ge=0)
    processing_error_count: int = Field(ge=0)
    oldest_pending_at: datetime | None = None
    latest_snapshot_at: datetime | None = None

    @field_validator("oldest_pending_at", "latest_snapshot_at", mode="after")
    @classmethod
    def _normalize_dt(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v) if v is not None else None

    @field_serializer("oldest_pending_at", "latest_snapshot_at")
    def _serialize_dt(self, v: datetime | None) -> str | None:
        return format_utc_z(v) if v is not None else None


class HealthView(ContractModel):
    status: str


class ErrorResponse(ContractModel):
    reason_code: ReasonCode
    message: str
    request_id: str


class CheckedSubmission(ContractModel):
    event_id: str
    task_id: str
    entry_id: str
    submission_id: str
    ingress_id: str
    received_at: datetime
    correct: bool

    @field_validator("received_at", mode="after")
    @classmethod
    def _normalize_dt(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @field_serializer("received_at")
    def _serialize_dt(self, v: datetime) -> str:
        return format_utc_z(v)


class ApplyResult(ContractModel):
    new_solve: bool
    winner_changed: bool
    unique_solves: int = Field(ge=0)


class PreparedCtfAnswer(ContractModel):
    checker_type: Literal["exact_flag_v1"] = "exact_flag_v1"
    checker_version: str
    key_version: str
    digest: str


class PreparedNumericAnswer(ContractModel):
    checker_type: Literal["numeric_v1"] = "numeric_v1"
    checker_version: str
    value: str


PreparedAnswer = Annotated[
    Union[PreparedCtfAnswer, PreparedNumericAnswer],
    Field(discriminator="checker_type"),
]


class CtfTaskConfig(ContractModel):
    task_id: str
    module_key: str = "ctf"
    module_version: str = "1.0.0"
    checker_type: Literal["exact_flag_v1"] = "exact_flag_v1"
    checker_version: str = "1.0.0"
    config_version: int = Field(ge=1)
    reference_digest: str
    key_version: str
    scoring_config: ScoringConfig


class NumericTaskConfig(ContractModel):
    task_id: str
    module_key: str = "numeric"
    module_version: str = "1.0.0"
    checker_type: Literal["numeric_v1"] = "numeric_v1"
    checker_version: str = "1.0.0"
    config_version: int = Field(ge=1)
    expected_value: str
    absolute_tolerance: str
    scoring_config: ScoringConfig


StoredTaskConfig = Annotated[
    Union[CtfTaskConfig, NumericTaskConfig],
    Field(discriminator="checker_type"),
]


class IngressRunView(ContractModel):
    ingress_run_id: str
    event_id: str
    ingress_id: str
    status: IngressStatus
    started_at: datetime
    drained_at: datetime | None = None

    @field_validator("started_at", "drained_at", mode="after")
    @classmethod
    def _normalize_dt(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v) if v is not None else None

    @field_serializer("started_at", "drained_at")
    def _serialize_dt(self, v: datetime | None) -> str | None:
        return format_utc_z(v) if v is not None else None