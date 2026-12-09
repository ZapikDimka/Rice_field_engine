-- В автономному scoring власника таблиці events замінює fixture. Старі події набору належать CTF v1;
-- у спільній БД ці поля вже з першої міграції заповнює каталог.
ALTER TABLE events
    ADD COLUMN module_key text COLLATE "C" NOT NULL DEFAULT 'ctf',
    ADD COLUMN module_version text COLLATE "C" NOT NULL DEFAULT '1';
