# Каталог і доступ (учасник 1)

Профіль `catalog` — автономний внесок учасника 1: облікові записи й сесії, події та їх публікація, участь і команди, напрями й завдання з трьома режимами відкриття, приватні файли за тимчасовими посиланнями, журнал аудиту. Власні PostgreSQL і S3-сховище; коду приймання та заліку цей профіль не запускає. Прогрес розв’язань для режиму `after_solve` дає синхронна тестова підміна `FixtureProgressReader` (`tests/catalog_doubles.py`) зі списків `solved_tasks` у `catalog_cases`.

## Старт із чистої копії (PowerShell)

Потрібні Docker Desktop (Linux containers) і Docker Compose. З кореня репозиторію:

```powershell
if (!(Test-Path .env)) { New-Item .env -ItemType File | Out-Null }
foreach ($k in 'CATALOG_DB_PASSWORD','CATALOG_S3_SECRET','FLAG_HMAC_KEY','SESSION_SECRET','DEMO_PASSWORD') {
  if (-not (Select-String -Path .env -Pattern "^$k=" -Quiet)) { "$k=$([guid]::NewGuid().ToString('N'))" | Add-Content .env -Encoding ascii }
}
$c = @('compose','-f','compose.catalog.yaml','-p','rice-catalog','--profile','catalog')
docker @c build migrate
docker @c up -d --wait api-a
docker @c logs seed
Start-Process 'http://127.0.0.1:18773/ui'
```

Входи демо: `org` (організатор події E1), `u1`–`u4` (учасники команд G1–G3 з фікстури), пароль — `DEMO_PASSWORD` з `.env`. Схема й seed виконуються до старту API; повторний `docker @c run --rm --no-deps seed` нічого не дублює. Подія E1 має час фікстури (1–2 грудня 2026 UTC). Копія з тими самими правилами, що стартує через N хвилин (для показу реєстрації та відкриття за часом):

```powershell
docker @c run --rm --no-deps seed python -m tests.profile.catalog_demo --event E2 --start-in-minutes 10
```

Порти лише на 127.0.0.1: API `CATALOG_PORT` (18773), сховище `CATALOG_FILES_PORT` (18779) — браузер завантажує байти напряму за підписаним посиланням, минаючи API. Мережа — `CATALOG_SUBNET` (типово `10.253.74.0/24`). `docker @c down` зберігає томи; `down -v` видаляє дані лише цього стенда.

**Сховище.** Образи MinIO більше не публікуються в Docker Hub/Quay, тому сервіс `files` — SeaweedFS `3.97` (S3-сумісний, ТЗ §6 дозволяє «MinIO або сумісний образ із зафіксованою версією»). Єдина ідентичність має ключі з `.env`; анонімні, підроблені й прострочені запити отримують 403. `Content-Disposition: attachment` зберігається з об’єктом, бо SeaweedFS не виконує `response-content-disposition`.

## Тести

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools/test_catalog.ps1
```

Одноразовий проєкт зі свіжими PostgreSQL і сховищем: `check_contracts.py`, `tests/unit` (зокрема правила каталогу), потім `tests/integration/test_catalog_*.py`. У профілі scoring ці інтеграційні тести пропускаються (`requires_catalog`).

| Перевірка | Де |
|---|---|
| Офіційні `catalog_cases`, межі вікна, сезонний час, цикли | `tests/unit/test_catalog_rules.py` |
| CTF-перевірник проти `submit_cases`, JSON проти схеми | `tests/unit/test_catalog_ctf_and_types.py` |
| T01 — змінює лише власник, коди відповіді, аудит із `X-Request-ID` | `test_catalog_api.py::test_t01_…` |
| T02 — три режими відкриття, закрита картка без умови, файл лише за підписом, цикл і вікно блокують публікацію | `test_catalog_access.py::test_t02_…` |
| T03 — прогрес команди спільний, особистий — ні | `test_catalog_access.py::test_t03_…` |
| T04 — реєстрація закривається на старті, посилання обмежене `end_at`, той самий старт у трьох поясах | `test_catalog_access.py::test_t04_…` |
| Порти для приймання: моделі й коди помилок приймання, CSRF, сесія каталогу замість `X-User-Id`, правила відкриття та еталон у справжньому застосунку приймання, аудит повторної постановки в чергу | `tests/unit/test_catalog_intake_ports.py`, `test_catalog_intake_bridge.py` |

## HTTP і сторінки

JSON API — 20 операцій каталогу з `contracts/openapi.json` (ті самі `operationId`) плюс `/health/live`, `/health/ready`. Сесія — cookie `competition_session` (HttpOnly); CSRF — cookie `competition_csrf`, яку клієнт повертає в `X-CSRF-Token` (сервер порівнює з дайджестом у `user_sessions`). Помилки — `ErrorResponse` з кодами розділу 9 словника.

HTML — під `/ui` (звичайні форми, без фонових запитів): каталог подій із входом, `event_detail`, `task_detail`, `organizer_dashboard`, `event_form`. Правила балів задаються для завдання **до** публікації. Для часу старту, фінішу і відкриття використовується IANA-пояс події: неіснуюча година відхиляється, а для години, що трапляється двічі, можна обрати перше або друге входження. Для учасника сервер не видає файлове посилання, якщо залишок вікна менший від однієї секунди (мінімальний строк підпису).

## Стик із компонентами колег

```python
from competition_engine.catalog.runtime import build_catalog
catalog = build_catalog()                 # DEPLOYMENT_PROFILE=integrated → ProgressPort = ScoreLedger
catalog_access = catalog.catalog_access   # CatalogAccessPort для приймання
task_config_reader = catalog.task_config_reader
session_service = catalog.session_service # resolve_user(cookie competition_session) → author_id
```

- **Учасник 2 — асинхронні порти** (`catalog/intake_bridge.py`). `build_intake_ports()` повертає `AsyncCatalogAccess`, `AsyncTaskConfigReader`, `CatalogSessionResolver` і `AsyncAuditWriter` для `create_intake_app`. Із `DEPLOYMENT_PROFILE=integrated` приймання підставляє їх саме (`intake/api.py`; worker бере звідти лише `AsyncTaskConfigReader`). Синхронні сервіси каталогу виконуються в окремому потоці. Відповіді перетворюються на моделі `contracts/models`, а `DomainError` — на `CompetitionError` з тим самим `reason_code`; недоступна БД каталогу дає `service_unavailable`. Сесія береться з cookie `competition_session`, а `X-User-Id` ігнорується. POST та інші методи, що змінюють стан, вимагають `X-CSRF-Token`. Аудит повторної постановки в чергу пишеться в `audit_records` у транзакції приймання. Пул каталогу приймає й `DATABASE_URL` у формі `postgresql+asyncpg://`.
- **Доступ і версії.** `resolve_access(task_id, author_id, received_at)` повертає `TaskAccessContext` на момент приймання. `task_config_reader.get_config(task_id, config_version)` повертає приватну конфігурацію відповідного типу: `CtfTaskConfig` з HMAC або `NumericTaskConfig` з десятковим еталоном і допуском. Еталон не входить до публічного API.
- **CTF.** Каталог готує відбиток еталона, а приймання перевіряє відповідь. Для `exact_flag_v1` використовується UTF-8, `strip()` без зміни регістру й HMAC-SHA256. Для спільних даних потрібні однаковий `FLAG_HMAC_KEY` та узгоджена `FLAG_HMAC_KEY_VERSION`.
- **Числова вікторина.** Виберіть `numeric` під час створення події в студії. У завдання `numeric_v1` організатор задає еталон і абсолютну похибку. При повторному відкритті редактора зберігається значення допуску, але не показується еталон. [Відтворюваний сценарій T11](defense.md).
- **Учасник 3.** Каталог читає `task_scores.unique_solves/ordinary_value` для карток завдань (в автономному профілі — підміна `tests/profile/catalog_external.sql`). `publish_event` встановлює `published_at` і вирівнює `tasks.config_version` з `events.config_version` — саме це перевіряє `ScoreLedger.apply_checked`.
- **Порядок міграцій у спільній БД:** `competition_engine.catalog.migrate` (без `--standalone`) → intake → scoring (без `--standalone`).

## Рішення та доповнення словника (на погодження команди)

| Що | Чому |
|---|---|
| `contracts/errors.py` · `DomainError(reason_code, message)` з таблицею HTTP-статусів | порти не визначали спосіб повідомити про відмову; спільний тип замість імпорту внутрішніх класів каталогу |
| `CompetitionModule.build_task_config(...)` у `contracts/modules.py` | контракт модуля не мав способу перетворити введений еталон на приватну конфігурацію |
| `SessionService.authenticate` повертає `IssuedSession` (підклас `SessionView` із прихованими токенами); додано `verify_csrf`, `update_timezone` | токени для cookie мусять вийти з сервісу, тіло відповіді лишається `SessionView` |
| `TaskCatalog.save_task(..., task_id=None)`, `replace_draft_task`, `edit_task_text`, `preview_task`, `create_track`, `list_tracks` | словник давав лише `save_task`; решта — імена `operationId` |
| Стан події: зберігається `draft`/`scheduled` (і `finalizing`/`finished` від колег), у відповідях — похідний за часом (`live` після `start_at`) | **відкрите питання M2:** ніхто не записує `scheduled → live`, а видавець рейтингу вибирає `state IN ('live','finalizing')`. Варіанти: видавець бере `published_at IS NOT NULL AND start_at <= now()`, або окремий крок переводить стан |
| Після публікації змінюються лише назва/опис події й тексти завдань (FR-05); `PUT /tasks/{id}`, нові напрями, завдання й вкладення — 409 `invalid_transition` | правила заліку зафіксовані версією |
| Вкладення `failed` невидимі й не блокують публікацію; блокує лише `staged` | маршруту видалення вкладення немає |
| Організатор не реєструється у власній події (403); реєстрація й вихід закриваються на `start_at` (D-04) | ТЗ §1, рішення D-04 |
| Сторінки під `/ui`, додаткові шаблони `base.html`, `event_list.html`, `error.html` | словник не мав сторінки входу та каталогу подій |

## P1 — стартовий пік

Методика й запуск: [load/P1.md](../load/P1.md) (`py -3.12 load/p1.py --project <окремий проєкт>`). Перший автономний прогін 01.12.2026 і його межі: [evidence/catalog-p1.md](../evidence/catalog-p1.md). Коротко: видача посилань упирається в одне ядро API (~230–280/с; сплеск із 500 запитів ≈ 2 с), передачі з сховища до верху сітки без відмов (1 МБ × 800/с, 25 МБ × 64/с).

Повтор на зафіксованій ревізії `7de62a09d5` (окремий стенд Windows, той самий seed, 500 учасників): при [100 запитах/с](../load/results/20261208T201428Z-fd8e78/report.md) пройшли 3/6 вікон, при [50 запитах/с](../load/results/20261208T201810Z-9c2314/report.md) — 6/6. Це перевірена швидкість видачі посилань, не повтор передачі байтів чи сплеску.

**Що залишається команді:** спільний стенд M2/M3, P1 із паралельними контрольними поданнями в реальний intake і спільний P4. Автономне приймання T01–T04 та журнал повторної перевірки: [evidence/catalog-acceptance.md](../evidence/catalog-acceptance.md).
