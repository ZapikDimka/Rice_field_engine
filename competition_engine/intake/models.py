from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class IntakeBase(DeclarativeBase):
    pass


class IngressRunModel(IntakeBase):
    __tablename__ = "ingress_runs"

    ingress_run_id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[str] = mapped_column(Text, nullable=False)
    ingress_id: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    drained_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('accepting', 'draining', 'drained')",
            name="ck_ingress_runs_status",
        ),
        Index("ix_ingress_runs_event_status", "event_id", "status"),
    )


class SubmissionModel(IntakeBase):
    __tablename__ = "submissions"

    submission_id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[str] = mapped_column(Text, nullable=False)
    task_id: Mapped[str] = mapped_column(Text, nullable=False)
    entry_id: Mapped[str] = mapped_column(Text, nullable=False)
    author_id: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ingress_id: Mapped[str] = mapped_column(Text, nullable=False)
    ingress_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("ingress_runs.ingress_run_id"),
        nullable=False,
    )
    checker_version: Mapped[str] = mapped_column(Text, nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False)
    prepared_answer: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    correct: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "event_id",
            "author_id",
            "idempotency_key",
            name="uq_submissions_event_author_key",
        ),
        CheckConstraint("config_version > 0", name="ck_submissions_config_version_pos"),
        CheckConstraint("retry_count >= 0", name="ck_submissions_retry_count_nonneg"),
        CheckConstraint(
            "status IN ('pending', 'incorrect', 'correct', 'already_solved', 'processing_error')",
            name="ck_submissions_status",
        ),
        Index(
            "ix_submissions_pending",
            "retry_at",
            "received_at",
            "submission_id",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_submissions_entry_time",
            "event_id",
            "entry_id",
            "received_at",
        ),
        Index(
            "ix_submissions_event_status",
            "event_id",
            "status",
            "received_at",
        ),
    )