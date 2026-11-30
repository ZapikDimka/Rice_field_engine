CREATE TABLE leaderboard_snapshots (
    snapshot_id text COLLATE "C" PRIMARY KEY,
    event_id text COLLATE "C" NOT NULL REFERENCES events (event_id),
    version bigint NOT NULL CHECK (version > 0),
    built_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    final boolean NOT NULL,
    status text NOT NULL CHECK (status IN ('building', 'ready')),
    -- Межі сторінок належать версії, а не поточному оточенню API.
    page_size integer NOT NULL CHECK (page_size > 0),
    total_entries bigint NOT NULL DEFAULT 0 CHECK (total_entries >= 0),
    CONSTRAINT uq_snapshots_event_version UNIQUE (event_id, version)
);
CREATE UNIQUE INDEX uq_snapshots_event_final ON leaderboard_snapshots (event_id) WHERE final;

CREATE TABLE leaderboard_snapshot_rows (
    snapshot_id text COLLATE "C" NOT NULL REFERENCES leaderboard_snapshots ON DELETE CASCADE,
    entry_id text COLLATE "C" NOT NULL,
    display_name text NOT NULL,
    points bigint NOT NULL CHECK (points >= 0),
    firsts bigint NOT NULL CHECK (firsts >= 0),
    solves bigint NOT NULL CHECK (solves >= firsts),
    rank bigint NOT NULL CHECK (rank > 0),
    PRIMARY KEY (snapshot_id, entry_id)
);
CREATE INDEX ix_snapshot_rows_page ON leaderboard_snapshot_rows (snapshot_id, rank, entry_id);
