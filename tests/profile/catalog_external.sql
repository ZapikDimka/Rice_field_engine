-- Лише автономний профіль catalog: у спільній БД task_scores створює учасник 3 (db/migrations/scoring).
-- Каталог читає з неї unique_solves та ordinary_value для карток завдань.
CREATE TABLE task_scores (
    task_id text COLLATE "C" PRIMARY KEY,
    event_id text COLLATE "C" NOT NULL,
    unique_solves bigint NOT NULL DEFAULT 0 CHECK (unique_solves >= 0),
    ordinary_value bigint NOT NULL DEFAULT 0 CHECK (ordinary_value >= 0),
    FOREIGN KEY (event_id, task_id) REFERENCES tasks (event_id, task_id)
);
