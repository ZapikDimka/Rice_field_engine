CREATE TABLE IF NOT EXISTS ingress_runs (
    ingress_run_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    ingress_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('accepting', 'draining', 'drained')),
    started_at TIMESTAMPTZ NOT NULL,
    drained_at TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS ix_ingress_runs_event_status
    ON ingress_runs (event_id, status);

CREATE TABLE IF NOT EXISTS submissions (
    submission_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    author_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    fingerprint BYTEA NOT NULL,
    received_at TIMESTAMPTZ NOT NULL,
    ingress_id TEXT NOT NULL,
    ingress_run_id TEXT NOT NULL REFERENCES ingress_runs(ingress_run_id),
    checker_version TEXT NOT NULL,
    config_version INTEGER NOT NULL CHECK (config_version > 0),
    prepared_answer JSONB NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'incorrect', 'correct', 'already_solved', 'processing_error')
    ),
    correct BOOLEAN NULL,
    checked_at TIMESTAMPTZ NULL,
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    retry_at TIMESTAMPTZ NULL,
    error_code TEXT NULL,
    CONSTRAINT uq_submissions_event_author_key UNIQUE (event_id, author_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS ix_submissions_pending
    ON submissions (retry_at, received_at, submission_id)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS ix_submissions_entry_time
    ON submissions (event_id, entry_id, received_at);

CREATE INDEX IF NOT EXISTS ix_submissions_event_status
    ON submissions (event_id, status, received_at);