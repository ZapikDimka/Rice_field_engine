-- Лише автономний профіль: у спільній БД ці таблиці створюють учасники 1 і 2.
CREATE TABLE events (
    event_id text COLLATE "C" PRIMARY KEY, config_version integer NOT NULL DEFAULT 1,
    state text NOT NULL DEFAULT 'live', end_at timestamptz NOT NULL,
    published_at timestamptz DEFAULT now()
);
CREATE TABLE entries (
    entry_id text COLLATE "C" PRIMARY KEY, event_id text COLLATE "C" NOT NULL REFERENCES events,
    kind text NOT NULL DEFAULT 'team', display_name text NOT NULL,
    UNIQUE (event_id, entry_id)
);
CREATE TABLE tasks (
    task_id text COLLATE "C" PRIMARY KEY, event_id text COLLATE "C" NOT NULL REFERENCES events,
    config_version integer NOT NULL DEFAULT 1, scoring_config jsonb NOT NULL,
    UNIQUE (event_id, task_id)
);
CREATE TABLE submissions (
    submission_id text COLLATE "C" PRIMARY KEY, event_id text COLLATE "C" NOT NULL,
    task_id text COLLATE "C" NOT NULL, entry_id text COLLATE "C" NOT NULL,
    received_at timestamptz NOT NULL, ingress_id text COLLATE "C" NOT NULL,
    status text NOT NULL DEFAULT 'pending', correct boolean, checked_at timestamptz,
    FOREIGN KEY (event_id,task_id) REFERENCES tasks(event_id,task_id),
    FOREIGN KEY (event_id,entry_id) REFERENCES entries(event_id,entry_id),
    UNIQUE (event_id,task_id,entry_id,submission_id)
);
CREATE TABLE ingress_runs (
    ingress_run_id text COLLATE "C" PRIMARY KEY, event_id text COLLATE "C" NOT NULL REFERENCES events,
    ingress_id text COLLATE "C" NOT NULL, status text NOT NULL, drained_at timestamptz
);
