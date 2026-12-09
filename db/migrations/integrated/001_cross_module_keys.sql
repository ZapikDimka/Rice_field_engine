-- Лише спільна БД (профіль integrated), після міграцій catalog → intake → scoring.
-- Зв'язки приймання з каталогом: у автономному профілі intake цих таблиць каталогу немає.
-- Видавець рейтингу розраховує на FK ingress_runs → events (FOR UPDATE чекає реєстрацій запусків).
ALTER TABLE submissions
    ADD CONSTRAINT fk_submissions_task FOREIGN KEY (event_id, task_id) REFERENCES tasks (event_id, task_id),
    ADD CONSTRAINT fk_submissions_entry FOREIGN KEY (event_id, entry_id) REFERENCES entries (event_id, entry_id),
    ADD CONSTRAINT fk_submissions_author FOREIGN KEY (author_id) REFERENCES users (user_id);

ALTER TABLE ingress_runs
    ADD CONSTRAINT fk_ingress_runs_event FOREIGN KEY (event_id) REFERENCES events (event_id);
