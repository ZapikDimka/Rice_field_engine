-- Спільна схема з каталогом і заліком (працює й в автономному профілі intake).
-- 1) Ідентифікатори порівнюються побайтово (COLLATE "C"), як у таблицях каталогу та заліку:
--    без цього рівність submissions.task_id = tasks.task_id не має визначеного правила порівняння,
--    а порядок submission_id для першого розв'язання залежав би від локалі БД.
-- 2) Ключ (event_id, task_id, entry_id, submission_id), на який посилаються solves і task_scores.
ALTER TABLE ingress_runs
    ALTER COLUMN ingress_run_id TYPE text COLLATE "C",
    ALTER COLUMN event_id TYPE text COLLATE "C",
    ALTER COLUMN ingress_id TYPE text COLLATE "C";

ALTER TABLE submissions
    ALTER COLUMN submission_id TYPE text COLLATE "C",
    ALTER COLUMN event_id TYPE text COLLATE "C",
    ALTER COLUMN task_id TYPE text COLLATE "C",
    ALTER COLUMN entry_id TYPE text COLLATE "C",
    ALTER COLUMN author_id TYPE text COLLATE "C",
    ALTER COLUMN idempotency_key TYPE text COLLATE "C",
    ALTER COLUMN ingress_id TYPE text COLLATE "C",
    ALTER COLUMN ingress_run_id TYPE text COLLATE "C";

ALTER TABLE submissions
    ADD CONSTRAINT uq_submissions_scoring_key UNIQUE (event_id, task_id, entry_id, submission_id);
