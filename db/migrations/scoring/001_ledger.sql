CREATE TABLE solves (
    event_id text COLLATE "C" NOT NULL,
    task_id text COLLATE "C" NOT NULL,
    entry_id text COLLATE "C" NOT NULL,
    earliest_correct_submission_id text COLLATE "C" NOT NULL,
    CONSTRAINT uq_solves_task_entry PRIMARY KEY (task_id, entry_id),
    FOREIGN KEY (event_id, task_id) REFERENCES tasks (event_id, task_id),
    FOREIGN KEY (event_id, entry_id) REFERENCES entries (event_id, entry_id),
    FOREIGN KEY (event_id, task_id, entry_id, earliest_correct_submission_id)
        REFERENCES submissions (event_id, task_id, entry_id, submission_id)
);

CREATE INDEX ix_solves_progress ON solves (event_id, entry_id, task_id);

CREATE TABLE task_scores (
    task_id text COLLATE "C" PRIMARY KEY,
    event_id text COLLATE "C" NOT NULL,
    unique_solves bigint NOT NULL DEFAULT 0 CHECK (unique_solves >= 0),
    winner_entry_id text COLLATE "C",
    first_submission_id text COLLATE "C",
    ordinary_value bigint NOT NULL DEFAULT 0 CHECK (ordinary_value >= 0),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    CHECK ((unique_solves = 0) = (winner_entry_id IS NULL)),
    CHECK ((unique_solves = 0) = (first_submission_id IS NULL)),
    FOREIGN KEY (event_id, task_id) REFERENCES tasks (event_id, task_id),
    FOREIGN KEY (task_id, winner_entry_id) REFERENCES solves (task_id, entry_id),
    FOREIGN KEY (event_id, task_id, winner_entry_id, first_submission_id)
        REFERENCES submissions (event_id, task_id, entry_id, submission_id)
);
