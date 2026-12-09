-- Покоління змінює лише процес, що захопив сесійний advisory lock свого INGRESS_ID.
CREATE TABLE ingress_owners (
    ingress_id text COLLATE "C" PRIMARY KEY,
    epoch bigint NOT NULL CHECK (epoch > 0)
);

-- NULL зберігає невідоме походження старих запусків. Не приписуємо їх першому новому процесу.
ALTER TABLE ingress_runs ADD COLUMN owner_epoch bigint, ADD COLUMN recovered_by_epoch bigint,
    ADD CONSTRAINT ck_ingress_recovery_evidence CHECK (
        recovered_by_epoch IS NULL OR (owner_epoch IS NOT NULL AND recovered_by_epoch = owner_epoch + 1
                                       AND status = 'drained' AND drained_at IS NOT NULL)
    );
CREATE INDEX ix_ingress_runs_recovery ON ingress_runs (ingress_id, owner_epoch)
    WHERE status <> 'drained';

-- Спільне блокування до COMMIT/ROLLBACK: зміна покоління чекає навіть реєстрації,
-- яка ще не видима у ingress_runs. Після очікування PostgreSQL перевіряє epoch знову.
CREATE FUNCTION register_owned_ingress_run() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.owner_epoch := nullif(current_setting('rice.ingress_epoch', true), '')::bigint;
    PERFORM FROM ingress_owners
        WHERE ingress_id = NEW.ingress_id AND epoch = NEW.owner_epoch FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Немає чинного власника для реєстрації запуску' USING ERRCODE = 'PIR01';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER register_owned_ingress_run BEFORE INSERT ON ingress_runs
    FOR EACH ROW EXECUTE FUNCTION register_owned_ingress_run();

-- І штатний drain, і звірка після аварії виконують UPDATE цього самого рядка.
-- Вони дочекаються кожної транзакції запису. Пізній INSERT не пройде після drained;
-- draining ще дозволяє завершити вчасні запити, допущені трекером до закриття.
CREATE FUNCTION check_submission_ingress_run() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM FROM ingress_runs
        WHERE ingress_run_id = NEW.ingress_run_id AND ingress_id = NEW.ingress_id
          AND event_id = NEW.event_id AND status IN ('accepting', 'draining')
          AND owner_epoch = nullif(current_setting('rice.ingress_epoch', true), '')::bigint
        FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Запуск закритий або належить іншому поколінню вузла' USING ERRCODE = 'PIR01';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER check_submission_ingress_run BEFORE INSERT ON submissions
    FOR EACH ROW EXECUTE FUNCTION check_submission_ingress_run();
