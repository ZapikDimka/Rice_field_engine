-- Каталог і доступ (учасник 1). У спільній БД виконується ПЕРЕД міграціями intake і scoring.
-- Усі ID — text COLLATE "C": той самий побайтовий порядок, що й у Python та в таблицях заліку.

CREATE TABLE users (
    user_id text COLLATE "C" PRIMARY KEY,
    login text NOT NULL,
    public_name text NOT NULL CHECK (length(public_name) BETWEEN 1 AND 200),
    password_hash text NOT NULL,
    role text NOT NULL CHECK (role IN ('organizer', 'participant')),
    timezone text NOT NULL DEFAULT 'UTC',
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_users_login UNIQUE (login)
);

CREATE TABLE user_sessions (
    session_id text COLLATE "C" PRIMARY KEY,
    user_id text COLLATE "C" NOT NULL REFERENCES users ON DELETE CASCADE,
    token_digest bytea NOT NULL,
    csrf_digest bytea NOT NULL,
    expires_at timestamptz NOT NULL,
    CONSTRAINT uq_user_sessions_token UNIQUE (token_digest)
);

CREATE TABLE events (
    event_id text COLLATE "C" PRIMARY KEY,
    owner_id text COLLATE "C" NOT NULL REFERENCES users,
    title text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    description text NOT NULL DEFAULT '',
    mode text NOT NULL CHECK (mode IN ('individual', 'team')),
    timezone text NOT NULL,
    start_at timestamptz NOT NULL,
    end_at timestamptz NOT NULL,
    module_key text COLLATE "C" NOT NULL,
    config_version integer NOT NULL DEFAULT 1 CHECK (config_version >= 1),
    state text NOT NULL DEFAULT 'draft'
        CHECK (state IN ('draft', 'scheduled', 'live', 'finalizing', 'finished')),
    published_at timestamptz,
    module_version text COLLATE "C" NOT NULL,
    CHECK (start_at < end_at),
    CHECK ((state = 'draft') = (published_at IS NULL))
);
CREATE INDEX ix_events_owner ON events (owner_id);

CREATE TABLE entries (
    entry_id text COLLATE "C" PRIMARY KEY,
    event_id text COLLATE "C" NOT NULL REFERENCES events,
    kind text NOT NULL CHECK (kind IN ('individual', 'team')),
    display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 200),
    invite_digest bytea,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (event_id, entry_id),
    CHECK (kind = 'team' OR invite_digest IS NULL)
);
CREATE UNIQUE INDEX uq_entries_invite ON entries (invite_digest) WHERE invite_digest IS NOT NULL;

CREATE TABLE memberships (
    event_id text COLLATE "C" NOT NULL,
    entry_id text COLLATE "C" NOT NULL,
    user_id text COLLATE "C" NOT NULL REFERENCES users,
    joined_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_memberships_event_user PRIMARY KEY (event_id, user_id),
    FOREIGN KEY (event_id, entry_id) REFERENCES entries (event_id, entry_id) ON DELETE CASCADE
);
CREATE INDEX ix_memberships_entry ON memberships (event_id, entry_id);

CREATE TABLE tracks (
    track_id text COLLATE "C" PRIMARY KEY,
    event_id text COLLATE "C" NOT NULL REFERENCES events,
    title text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    sort_order integer NOT NULL DEFAULT 0,
    UNIQUE (event_id, track_id)
);

CREATE TABLE tasks (
    task_id text COLLATE "C" PRIMARY KEY,
    event_id text COLLATE "C" NOT NULL REFERENCES events,
    track_id text COLLATE "C" NOT NULL,
    title text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    statement text NOT NULL DEFAULT '',
    unlock_rule text NOT NULL CHECK (unlock_rule IN ('at_start', 'after_solve', 'at_time')),
    opens_at timestamptz,
    prerequisite_task_id text COLLATE "C",
    checker_type text COLLATE "C" NOT NULL,
    checker_version text COLLATE "C" NOT NULL,
    checker_config_private jsonb NOT NULL,
    scoring_config jsonb NOT NULL,
    config_version integer NOT NULL DEFAULT 1 CHECK (config_version >= 1),
    UNIQUE (event_id, task_id),
    FOREIGN KEY (event_id, track_id) REFERENCES tracks (event_id, track_id),
    -- Попередник з тієї самої події; NULL не перевіряється (MATCH SIMPLE).
    FOREIGN KEY (event_id, prerequisite_task_id) REFERENCES tasks (event_id, task_id),
    CHECK (prerequisite_task_id IS DISTINCT FROM task_id),
    CONSTRAINT ck_tasks_unlock_fields CHECK (
        (unlock_rule = 'at_start' AND opens_at IS NULL AND prerequisite_task_id IS NULL) OR
        (unlock_rule = 'at_time' AND opens_at IS NOT NULL AND prerequisite_task_id IS NULL) OR
        (unlock_rule = 'after_solve' AND prerequisite_task_id IS NOT NULL AND opens_at IS NULL))
);
CREATE INDEX ix_tasks_event ON tasks (event_id, track_id, task_id);

CREATE TABLE attachments (
    attachment_id text COLLATE "C" PRIMARY KEY,
    task_id text COLLATE "C" NOT NULL REFERENCES tasks,
    file_name text NOT NULL CHECK (length(file_name) BETWEEN 1 AND 200),
    media_type text NOT NULL,
    object_key text COLLATE "C" NOT NULL,
    size_bytes bigint NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    checksum_sha256 text NOT NULL DEFAULT '',
    status text NOT NULL DEFAULT 'staged' CHECK (status IN ('staged', 'ready', 'failed')),
    CONSTRAINT uq_attachments_object_key UNIQUE (object_key),
    CHECK (status <> 'ready' OR length(checksum_sha256) = 64)
);
CREATE INDEX ix_attachments_task ON attachments (task_id, status);

CREATE TABLE audit_records (
    audit_id text COLLATE "C" PRIMARY KEY,
    actor_id text COLLATE "C",
    event_id text COLLATE "C",
    action text NOT NULL CHECK (action IN ('event_created', 'event_published', 'event_edited', 'task_saved',
        'attachment_saved', 'team_joined', 'attempt_requeued', 'event_finalized')),
    object_id text COLLATE "C",
    occurred_at timestamptz NOT NULL DEFAULT now(),
    request_id text COLLATE "C" NOT NULL
);
CREATE INDEX ix_audit_event_time ON audit_records (event_id, occurred_at);
