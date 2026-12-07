from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    deployment_profile: Literal["catalog", "intake", "scoring", "integrated"] = Field(
        default="intake",
        alias="DEPLOYMENT_PROFILE",
    )
    ingress_id: str = Field(
        default="A",
        alias="INGRESS_ID",
        min_length=1,
    )

    database_url: str = Field(
        default="postgresql+asyncpg://competition:competition@127.0.0.1:5433/competition_intake",
        alias="DATABASE_URL",
    )
    db_pool_size: int = Field(
        default=10,
        alias="DB_POOL_SIZE",
        ge=1,
    )

    flag_hmac_key: str = Field(
        default="dev-flag-hmac-secret-key-change-me",
        alias="FLAG_HMAC_KEY",
        min_length=8,
    )
    flag_hmac_key_version: str = Field(
        default="v1",
        alias="FLAG_HMAC_KEY_VERSION",
        min_length=1,
    )
    request_hmac_key: str = Field(
        default="dev-request-fingerprint-secret-key-change-me",
        alias="REQUEST_HMAC_KEY",
        min_length=8,
    )
    session_secret: str = Field(
        default="dev-session-secret-key-change-me",
        alias="SESSION_SECRET",
        min_length=8,
    )

    worker_batch_size: int = Field(
        default=16,
        alias="WORKER_BATCH_SIZE",
        ge=1,
    )
    worker_max_retries: int = Field(
        default=3,
        alias="WORKER_MAX_RETRIES",
        ge=1,
    )
    submission_max_bytes: int = Field(
        default=4096,
        alias="SUBMISSION_MAX_BYTES",
        ge=1,
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()