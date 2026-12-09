# Профіль integrated: каталог, приймання та рейтинг однією системою

Профіль `integrated` запускає код усіх трьох учасників на спільних PostgreSQL, Redis і S3-сховищі за одним Nginx. Автономні профілі `catalog`, `intake` і `scoring` не змінюються: кожен модуль має ті самі маршрути, сервіси й міграції, а все, що їх з’єднує, зібрано в точці складання `competition_engine/integrated/` (архітектура, §2 і §6).

## Запуск (PowerShell)

Потрібні Docker Desktop (Linux containers) і Docker Compose. Секрети не мають типових значень у `compose.integrated.yaml` — їх задає `.env` (у Git не потрапляє):

```powershell
if (!(Test-Path .env)) { New-Item .env -ItemType File | Out-Null }
foreach ($k in 'INTEGRATED_DB_PASSWORD','INTEGRATED_S3_SECRET','FLAG_HMAC_KEY','REQUEST_HMAC_KEY','SESSION_SECRET','DEMO_PASSWORD') {
  if (-not (Select-String -Path .env -Pattern "^$k=" -Quiet)) { "$k=$([guid]::NewGuid().ToString('N'))" | Add-Content .env -Encoding ascii }
}
$i = @('compose','-f','compose.integrated.yaml','-p','rice-integrated','--profile','integrated')
docker @i build migrate
docker @i up -d --wait gateway worker publisher
Start-Process 'http://127.0.0.1:18780/ui'
```

`migrate` і `seed` виконуються один раз до старту вузлів API. Входи демо: `org` (організатор), `u1`–`u4` (учасники), пароль — `DEMO_PASSWORD`. Демоподія E1 має час фікстури (1–2 грудня 2026 UTC), тож одразу після старту стенд її фіналізує; для показу змагання створіть нову подію в `/ui/organizer` або скопіюйте E1 зі стартом через N хвилин:

```powershell
docker @i run --rm --no-deps seed python -m tests.profile.catalog_demo --event E2 --start-in-minutes 5
```

Порти лише на 127.0.0.1: gateway `INTEGRATED_PORT` (18780), сховище `INTEGRATED_FILES_PORT` (18781). Мережа — `INTEGRATED_SUBNET` (типово `10.253.76.0/24`; якщо її вже зайняла інша мережа Docker, задайте вільну). `docker @i down` зберігає томи, `down -v` видаляє дані лише цього стенда.

Для демонстрації учасника створіть копію з `--start-in-minutes 0`, увійдіть як `u1` та відкрийте завдання A цієї копії. Кнопка подання повертає квитанцію в історії. Після F5 видно перевірений статус, у події — новий доступ команди, за посиланням «Рейтинг» — поточну версію. Монітор черги та перепостановка помилкової спроби в інтегрованому профілі доступні лише організатору-власнику відповідної події.

Наскрізний тест через gateway (каталог → приймання → worker → залік → рейтинг → фіналізація, близько 75 с):

```powershell
docker @i run --rm --no-deps -e INTEGRATED_BASE_URL=http://gateway migrate python -m pytest -q tests/integrated
```

Без `INTEGRATED_BASE_URL` і `DEMO_PASSWORD` тест пропускається, тож у наборах інших профілів він не заважає.

Змішаний тест завантаженості всього стенда: `py -3.12 -X utf8 load/integrated.py`. Він працює в **іншому одноразовому проєкті**, не зупиняє ваш демонстраційний стенд. [Методика, пороги, відмови та формат результатів](../load/INTEGRATED.md).

## Що робить точка складання

| Сервіс | Точка входу | Що всередині |
|---|---|---|
| `gateway` | `nginx.integrated.conf` | Єдина адреса, рівномірно між `api-a` і `api-b`; cookie сесії спільна для всіх модулів |
| `api-a`, `api-b` | `competition_engine.integrated.app:create_app` | Каталог, приймання, рейтинг і годинник життєвого циклу; `INGRESS_ID` = A / B |
| `worker` | `competition_engine.integrated.worker` | `VerificationWorker` учасника 2 з еталоном каталогу та заліком `ScoreLedger` |
| `publisher` | `competition_engine.scoring.runtime publish` | Видавець і фіналізатор учасника 3 без змін |
| `migrate` | `competition_engine.integrated.migrate` | catalog → intake → scoring → `db/migrations/integrated` |
| `seed` | `tests.profile.catalog_demo` | Демозаписи й подія E1 (у профілі integrated дозволено) |

**Маршрути.** Вузол передає запит застосунку-власнику без зміни шляху: приймання — `POST /tasks/{task_id}/submissions`, `/submissions/…`, `/events/{event_id}/submissions/…`, `/events/{event_id}/monitor`, `/metrics`; рейтинг — `/events/{event_id}/leaderboard` і `/leaderboard/view`, його лічильники кешу — `/metrics/leaderboard`; решта (зокрема `/health/*`, `/ui`) — каталог. Кожна відповідь має заголовок `X-Ingress-Id` вузла. `tests/unit/test_integrated_composition.py` звіряє таблицю з фактичними маршрутами трьох застосунків.

**Перемикання API.** У локальній мережі Nginx дає 250 мс на встановлення TCP-з’єднання з API (не на обробку запиту). Після першої невдалої спроби вузол тимчасово виключається на 3 с; доступний другий вузол можна спробувати в межах того самого запиту. Уже переданий POST проксі не дублює. Якщо клієнт не отримав квитанцію, він повторює подання з попереднім `Idempotency-Key`. Для діагностики: `docker @i logs --no-log-prefix gateway | Select-String '^gateway_failover '`. Рядок показує послідовність статусів API та підсумковий HTTP-статус клієнту; наприклад, `upstream_status="504, 200"` за `status=200` — успішне перемикання, а не клієнтська помилка.

**Іменовані об’єкти.** Один `score_ledger` є `progress_reader` каталогу (відкриття `after_solve` бачить залік одразу після COMMIT worker-а) і, через `LedgerFactSink`, `checked_fact_sink` worker-а. Приймання отримує від каталогу `catalog_access`, `task_config_reader` і сесії (`catalog/intake_bridge.py`); X-User-Id більше не довіряється.

**Атомарний залік (§3 п. 4).** `integrated/scoring_sink.py` виконує незмінний синхронний `ScoreLedger.apply_checked` на з’єднанні й у savepoint транзакції worker-а (`AsyncSession.run_sync` + `exec_driver_sql`, плейсхолдери `%s` → `$n`). Статус спроби, `solves` і `task_scores` фіксуються одним COMMIT; відкат savepoint повертає спробу на повтор.

**Годинник життєвого циклу** (`integrated/lifecycle.py`, у кожному вузлі API, раз на `LIFECYCLE_INTERVAL_MS`):

1. Зберігає `scheduled → live → finalizing` за часом БД: каталог показує похідний стан, а видавець рейтингу обирає події за збереженим.
2. Для `live`-події відкриває `ingress_run` цього вузла ще до першої спроби.
3. Після `end_at + DRAIN_GRACE_MS` намагається закрити приймання. Обгортка POST-маршруту відмічає повністю отримане тіло за серверним часом **до автентифікації**. Поки на вузлі є таке подання у вікні `[start_at, end_at)` для завдання цієї події, такт відкладає її `drained`. Відповіді після дедлайну, незавершені тіла й інші змагання не продовжують вікно.

Кроки ідемпотентні: обидва вузли виконують однакові `UPDATE` з умовою на стан, а запуски реєструє й закриває кожен лише власні. Після закриття запізнілий запит не відкриває нового запуску: повтор за ключем отримує свою квитанцію, нова спроба — `event_closed`.

**Ключ прапора.** Каталог закріплює `FLAG_HMAC_KEY_VERSION` в еталоні завдання, приймання — у підготовленій відповіді. Типові значення модулів різні («1» і «v1»), тому compose задає версію явно й однаково для всіх сервісів.

**Міграції.** Кожен модуль веде власний облік (`catalog_migrations`, `schema_migrations_intake`, `scoring_migrations`), спільні FK між таблицями різних власників — `integrated_migrations`. Тестові підміни (`--standalone`, `tests/profile/*external.sql`) у спільній БД не застосовуються. Вузли API міграцій не запускають (`run_migrations_on_startup=False`), тож два вузли не змагаються за схему.

## Відкриті питання

1. **Заміна загиблого API.** Перед обслуговуванням HTTP процес бере на окремому з’єднанні PostgreSQL виключний advisory lock для `INGRESS_ID` і реєструє нове покоління в `ingress_owners`. Зміна покоління чекає COMMIT/ROLLBACK транзакцій попередника; старий токен після цього не може записати нову спробу чи зареєструвати запуск. Лише запуски підтвердженого попередника цього ж вузла отримують `drained`, `drained_at` і `recovered_by_epoch`. Для живої події наступник відкриває власний запуск до HTTP. Завершена квитанція зберігається, перерваний запит **без** квитанції не вважається успіхом. Бар’єр усе одно чекає очікуваних вузлів, порожньої черги та усунення `processing_error`.

   При оновленні зупиніть старі API, виконайте інтегровані міграції, потім запускайте нову версію. Відкриті запуски старого формату (`owner_epoch IS NULL`) не можна автоматично приписувати новому процесу: вони потребують окремої звірки. Не переводьте їх у `drained` лише через тайм-аут. Одна репліка API на `INGRESS_ID`; якщо SQLite чи інший рушій не підтримує ці блокування, він не може замінити PostgreSQL.
2. **Межа дедлайну.** `DRAIN_GRACE_MS` — затримка першої спроби закриття, а не максимальний час обробки вчасного подання. Вчасний авторизований запит на доступне завдання може дочекатися БД й отримати квитанцію після `end_at`. Точна кінцева мить для **нових** спроб виключена; повтор підтвердженої операції повертає попередню квитанцію. Обрив мережі, аварія до COMMIT чи недоступна БД не дають гарантії приймання без квитанції.
3. **Годинник живе у вузлах API.** Коли обидва вузли зупинені, стани подій не просуваються, а нові події не фіналізуються, доки хоча б один вузол не повернеться.
4. **Версії знімків.** `publish_loop` створює нову версію рейтингу кожної live-події раз на `PUBLISH_INTERVAL_MS`, навіть без змін заліку; для довгих змагань таблиці знімків ростуть лінійно з часом.
