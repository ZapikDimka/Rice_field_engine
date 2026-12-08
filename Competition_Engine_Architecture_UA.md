# Архітектура та словник імен рушія онлайн-змагань

**Редакція 0.2.1 · 30 листопада 2026 · проєктна угода для команди з трьох розробників.** Основа — ТЗ 0.2 та його файл Competition_Contract_Examples.json. Правила змагань і тестові результати задає ТЗ. Цей документ фіксує запропоновані імена та форми даних на момент початку реалізації.

Для читання достатньо цього документа. У комплекті для Git є contracts/openapi.json для HTTP, contracts/types.schema.json для типів, contracts/names.json для назв, вихідний контрольний JSON і tools/check_contracts.py для перевірки цих файлів. Словник охоплює спільні поля, класи, об’єкти, методи, змінні конфігурації й інтерфейси MVP. Допоміжні локальні змінні всередині майбутніх функцій називає їхній автор за правилами нижче.

## 1. Архітектурне рішення

Два екземпляри FastAPI працюють з однією схемою даних PostgreSQL. У коді є три модулі з окремими власниками. Між ними — типізовані виклики в межах процесу; між контейнерами — HTTP, SQL, Redis і доступ до об’єктів за підписаною URL. Така межа дає всім трьом автономну розробку і дозволяє фіксувати перевірку та залік однією транзакцією. Застосунок розгортається на одному ноутбуці. Два вузли API ділять годинник і ресурси хоста.

```mermaid
flowchart TD
  B["Браузер"] --> G["Nginx"]
  G --> A["FastAPI A"]
  G --> Z["FastAPI B"]
  A --> DB["PostgreSQL"]
  Z --> DB
  A --> C["Redis"]
  Z --> C
  DB <--> W["Обробник перевірки та заліку"]
  DB <--> P["Видавець рейтингу"]
  P --> C
  B -->|"Тимчасове посилання від API"| F["Приватне файлове сховище"]
```

| Власник | Вихідний код відносно пакета competition_engine/ | Автономний запуск і результат |
|---|---|---|
| 1. Каталог і доступ | catalog/, templates/catalog/, catalog/modules.py, міграції catalog | Профіль catalog з власними БД і файлами. Контрольний список вирішених завдань замінює доступ до заліку. P1 — видача файлів. |
| 2. Приймання й перевірка | intake/, modules/ctf/checker.py, templates/intake/, міграції intake | Профіль intake, два API, PostgreSQL і worker. Тестовий каталог і накопичувач перевірених записів. P2 — квитанції під навантаженням. |
| 3. Залік і рейтинг | scoring/, modules/ctf/scoring.py, templates/scoring/, міграції scoring | Профіль scoring, PostgreSQL, publisher та Redis. Читає перевірені записи з JSON. P3 — читання знімка, P4 — спільний тест відмови. |

Адаптер modules/ctf/module.py об’єднує перевірку учасника 2 та формулу учасника 3. Репозиторій має кореневі compose.yaml, contracts/, examples/, load/, db/migrations/ та tests/. У tests/contracts/ зберігаються перевірки форматів, у tests/integration/ — тести повного стенда. Ті самі класи застосунку можуть працювати в різних контейнерах. Увесь код конкретного процесу збирається лише в його точці входу.

### Зв’язки записів у PostgreSQL

```mermaid
erDiagram
    EVENT ||--o{ ENTRY : registers
    ENTRY ||--o{ MEMBERSHIP : includes
    USER ||--o{ MEMBERSHIP : joins
    EVENT ||--o{ TRACK : defines
    TRACK ||--o{ TASK : groups
    TASK ||--o{ ATTACHMENT : provides
    TASK ||--o{ SUBMISSION : receives
    ENTRY ||--o{ SUBMISSION : submits
    TASK ||--o{ SOLVE : awards
    ENTRY ||--o{ SOLVE : earns
    EVENT ||--o{ LEADERBOARD_SNAPSHOT : publishes
    LEADERBOARD_SNAPSHOT ||--o{ LEADERBOARD_SNAPSHOT_ROW : contains
```

Одна спроба належить одночасно автору й заліковому запису. Solve посилається на найранішу правильну спробу; TaskScore зберігає переможця всього завдання. Таблиця зв’язків і повні поля наведені в розділі 5.

## 2. Межі трьох модулів

| Межа | Виклик і власник реалізації | Яка тестова підміна |
|---|---|---|
| Каталог → приймання | CatalogAccessPort.resolve_access(task_id, author_id, received_at) → TaskAccessContext. Реалізує 1, викликає 2. Доступ визначається на момент приймання. Окремий приватний пошук фіксованої конфігурації за task_id/config_version дає перевірнику еталон. | FixtureCatalogAccess використовує event, members, tasks та catalog_cases. |
| Перевірка → залік | CheckedFactSink.apply_checked(fact, tx) → ApplyResult. Реалізує 3, викликає 2 для кожної перевіреної спроби. Виклик і статус спроби фіксуються разом. | RecordingFactSink зберігає отримані факти для порівняння. Учасник 3 читає checked_facts напряму. |
| Залік → каталог | ProgressPort.get_solved_tasks(event_id, entry_id) → SolvedTaskSet. Реалізує 3, викликає 1. Після COMMIT каталог бачить прогрес без очікування публікації рейтингу. | FixtureProgressReader використовує solved_tasks зі сценаріїв каталогу. |

Початкові назви об’єктів у точці складання: catalog_access, submission_service, verification_worker, checked_fact_sink, score_ledger, progress_reader, leaderboard_reader. У повному стенді checked_fact_sink і progress_reader посилаються на той самий score_ledger. Тестові підміни доступні лише в тестових профілях. DTO між модулями належать contracts/, імпорти реалізацій — точці складання.

## 3. Від приймання до фінального рейтингу

1. **Квитанція.** POST /tasks/{task_id}/submissions приймає тіло з полем answer і заголовок Idempotency-Key. Довірене API фіксує received_at у UTC після отримання всього тіла, перед очікуванням БД. HTTP-клієнт не задає author_id, entry_id, received_at або ingress_id. Вузол API визначає їх із сесії, каталогу й свого запуску.
2. **Повтор і дедлайн.** Спочатку автентифікувати автора. У межах події знайти його попередню спробу за ключем; збіг fingerprint повертає ту саму квитанцію навіть після дедлайну. За іншого вмісту — 409 key_conflict. Нове подання потребує права доступу й умови start_at ≤ received_at < end_at. Для fingerprint використовуємо окремий ключ HMAC і однозначну серіалізацію task_id та початкового значення answer; правила тотожності HTTP-запиту окремі від нормалізації CTF-відповіді. Унікальний індекс закриває гонку між двома API. У конфлікті вставки повторно читаємо переможний запис і звіряємо відбиток. 202 повертається лише після COMMIT.
3. **Перевірка.** Worker вибирає pending із блокуванням SKIP LOCKED. ExactFlagChecker застосовує до еталона та відповіді однакову версію нормалізації з ТЗ. Для CTF у черзі зберігаються підготовлені відбитки та версія ключа. Помилка перевірника веде до відкладеної повторної спроби, після ліміту — processing_error. Діагностику повтору фіксуємо окремою транзакцією після відкату невдалого опрацювання.
4. **Атомарний залік.** Worker викликає apply_checked у відкритій транзакції. Для правильного факту блокуємо task_scores відповідного завдання; його рядок створюється під час публікації конфігурації або атомарно при першому доступі. Унікальність (task_id, entry_id) прибирає подвійний залік. Найранішу правильну спробу визначаємо за (received_at, ingress_id, submission_id). Для міток ID застосовуємо однаковий бінарний порядок у Python і PostgreSQL. Запізнілий факт із ранішим часом може змінити first blood навіть у вже зарахованої команди. Після відкату повтор безпечно обробляється заново. Якщо транзакція пакета охоплює кілька завдань, блокування беруться в одному відсортованому порядку.
5. **Динамічні бали.** При N=0 переможця немає. Перший має first_points, для N≥2 решта мають max(floor, base_points − decay × (N − 2)). Рядки старих подань залишаються фактами. Сума змінюється при побудові знімка. Порядок — points, firsts, solves за спаданням, повна рівність дає спільний rank. Для стабільної пагінації додаємо entry_id до порядку відображення вже після визначення rank.
6. **Знімки.** Publisher збирає один узгоджений зріз БД, фіксує рядки та їх версію транзакційно. Після COMMIT заповнює ключі сторінок у Redis і лише потім публікує latest. Публікації однієї події серіалізовані, покажчик рухається лише вперед. Версія в запиті фіксує набір сторінок. За пропуску в кеші читаємо ту саму версію з БД. F5 завантажує актуальну сторінку без фонових запитів браузера.
7. **Фіналізація.** Після end_at вузол закриває допуск і завершує запис вчасних спроб. Координатор звіряє перелік очікуваних запусків, їхні підтвердження drained і відсутність pending чи processing_error. Лише тоді створюється фінальний знімок і стан finished. Зниклий вузол залишає рейтинг попереднім до звірки. Під час закриття одного запуску перевірка доступу до списку активних приймань і заборона нових виконуються під тим самим локальним блокуванням. Це запобігає передчасній позначці drained, доки вчасна спроба очікує COMMIT. Один хост і одна БД обмежують обсяг гарантій стенда.

## 4. Правила назв

| Ділянка | Правило з прикладом |
|---|---|
| Python | Класи PascalCase (SubmissionService), функції й поля snake_case (accept_submission, received_at), enum-член LIVE, значення в JSON — live. Клас описує тип, змінна — роль конкретного об’єкта. |
| SQL | Таблиці у множині, назви колонок snake_case. Первинні ID мають предметні імена (task_id), той самий ключ у FK має те саме ім’я. Окремі ролі посилання мають імена author_id, owner_id, winner_entry_id. |
| JSON і HTTP | Поля snake_case. У публічної квитанції з ТЗ зберігаємо id, усередині заліку — submission_id. Імена аргументів URI — {event_id}, {task_id}. HTTP-заголовки — Idempotency-Key, X-CSRF-Token і X-Request-ID. |
| Ідентифікатори й час | На межі API ID є непрозорими рядками. Пропозиція для MVP — TEXT у PostgreSQL, нові ID генеруємо як UUID-рядки. Тестові E1, S1, G2 теж валідні. У БД час TIMESTAMPTZ, у Python timezone-aware datetime, у JSON ISO 8601 UTC із Z. Локальний пояс зберігаємо окремим IANA-іменем. |
| Одиниці | *_bytes — байти, *_seconds чи *_s — секунди, *_ms — мілісекунди, *_at — абсолютна мить. Уніфікований суфікс метрик часу — _seconds. Лічильник подій — _total. |
| Версії й стани | config_version позначає конфігурацію правил, checker_version — алгоритм перевірки, revision — стан заліку завдання, version рейтингу — готовий знімок, contract_version у тестових даних — формат набору. |

### Відповідність із бізнес-термінами та попередніми прикладами

| У ТЗ або фікстурі | У програмі |
|---|---|
| Людина, команда, особистий залік | User є людиною. Entry є одиницею заліку. Membership з’єднує user_id та entry_id в одній події. Командний і особистий режими описуються kind. Окремий клас Team для того самого запису не потрібен. |
| Подання / прапор / розв’язання | Submission — кожна зареєстрована спроба. answer — ввід із форми. Solve — один підтверджений успіх на завдання й учасника заліку. |
| Ідентифікатор у квитанції, мітка case_id | SubmissionReceipt.id відображає Submission.submission_id. Мітка case_id з тесту зіставляє приклад із реально згенерованим ID. |
| event.module, tasks[].unlock, prerequisite, demo_answer | Під час підготовки прикладу переходять у module_key, unlock_rule, prerequisite_task_id й еталон перевірника. Набір ТЗ зберігає свої початкові ключі. |
| Шаблонні {e}, {t}, {a}, {s} | У документації й коді відповідно event_id, task_id, attachment_id, submission_id. Структура адреси та семантика ТЗ зберігаються. |
| Описові поля схем ТЗ | User.id → user_id, Task.rule → unlock_rule, Attachment.bytes → size_bytes, Attachment.checksum → checksum_sha256, Submission.key → idempotency_key, Submission.state → status, Submission.result → correct. |
| first blood, score, rank | winner_entry_id визначає переможця окремого завдання, firsts — число таких перемог у рядку рейтингу. points — поточна сума, rank — місце. |



## 5. Сутності PostgreSQL та їхні поля

У кожному рядку вказані модель і таблиця, власник міграції, типи всіх полів та ключові обмеження. id → TEXT, utc → TIMESTAMPTZ, bytes → BYTEA, n → невід’ємне ціле, positive → ціле > 0, знак ? дозволяє SQL NULL. Обсяги байтів, сумарні бали та великі лічильники зберігаємо як BIGINT. Для посилань між подіями використовуємо складені FK або перевірку цілісності з відповідним індексом. enum у колонці — текст з обмеженим переліком значень.


### User · users

Учасник 1. Первинний ключ `user_id`. UNIQUE(login). Глядач працює анонімно; роль організатора доповнює права учасника.

Поля: `user_id: id`, `login: text`, `public_name: text`, `password_hash: text`, `role: AccountRole`, `timezone: text`, `created_at: utc`.


### UserSession · user_sessions

Учасник 1. Первинний ключ `session_id`. FK user_id → users. UNIQUE(token_digest). Клієнт отримує тільки випадковий токен.

Поля: `session_id: id`, `user_id: id`, `token_digest: bytes`, `csrf_digest: bytes`, `expires_at: utc`.


### Event · events

Учасник 1. Первинний ключ `event_id`. FK owner_id → users. start_at < end_at. Після публікації версію правил фіксуємо.

Поля: `event_id: id`, `owner_id: id`, `title: text`, `description: text`, `mode: EventMode`, `timezone: text`, `start_at: utc`, `end_at: utc`, `module_key: text`, `config_version: positive`, `state: EventState`, `published_at: utc?`, `module_version: text`.


### Entry · entries

Учасник 1. Первинний ключ `entry_id`. FK event_id → events. Окремий запис для команди або особи. UNIQUE(event_id,entry_id).

Поля: `entry_id: id`, `event_id: id`, `kind: EntryKind`, `display_name: text`, `invite_digest: bytes?`, `created_at: utc`.


### Membership · memberships

Учасник 1. Первинний ключ `event_id, user_id`. FK (event_id,entry_id) → entries, user_id → users. Одне членство на подію. В особистому режимі один член на entry.

Поля: `event_id: id`, `entry_id: id`, `user_id: id`, `joined_at: utc`.


### Track · tracks

Учасник 1. Первинний ключ `track_id`. FK event_id → events. UNIQUE(event_id,track_id).

Поля: `track_id: id`, `event_id: id`, `title: text`, `sort_order: int`.


### Task · tasks

Учасник 1. Первинний ключ `task_id`. FK (event_id,track_id) → tracks; попередник з тієї самої події. CHECK полів відкриття. Секретна конфігурація містить еталонний відбиток і версію ключа. При публікації перевірити відсутність циклу. UNIQUE(event_id,task_id).

Поля: `task_id: id`, `event_id: id`, `track_id: id`, `title: text`, `statement: text`, `unlock_rule: UnlockRule`, `opens_at: utc?`, `prerequisite_task_id: id?`, `checker_type: text`, `checker_version: text`, `checker_config_private: jsonb`, `scoring_config: jsonb`, `config_version: positive`.


### Attachment · attachments

Учасник 1. Первинний ключ `attachment_id`. FK task_id → tasks; UNIQUE(object_key). ready доступний лише після запису об’єкта та метаданих.

Поля: `attachment_id: id`, `task_id: id`, `file_name: text`, `media_type: text`, `object_key: text`, `size_bytes: n`, `checksum_sha256: text`, `status: AttachmentStatus`.


### Submission · submissions

Учасник 2. Первинний ключ `submission_id`. UNIQUE(event_id,author_id,idempotency_key); FK до завдання, залікового запису та автора відповідної події. prepared_answer містить підготовлені для модуля дані; CTF зберігає HMAC. Індекс черги за статусом, retry_at, received_at. Для одного ключа з іншим fingerprint повертається 409.

Поля: `submission_id: id`, `event_id: id`, `task_id: id`, `entry_id: id`, `author_id: id`, `idempotency_key: text`, `fingerprint: bytes`, `received_at: utc`, `ingress_id: text`, `ingress_run_id: id`, `checker_version: text`, `config_version: positive`, `prepared_answer: jsonb`, `status: SubmissionStatus`, `correct: bool?`, `checked_at: utc?`, `retry_count: n`, `retry_at: utc?`, `error_code: text?`.


### IngressRun · ingress_runs

Учасник 2. Первинний ключ `ingress_run_id`. Реєстр очікуваних вузлів для фіналізації. Кожен запуск має унікальний ID; у поданнях вказано запуск, який прийняв запит.

Поля: `ingress_run_id: id`, `event_id: id`, `ingress_id: text`, `status: IngressStatus`, `started_at: utc`, `drained_at: utc?`.


### Solve · solves

Учасник 3. Первинний ключ `task_id, entry_id`. UNIQUE(task_id,entry_id). FK на правильну спробу цієї ж трійки. Найраніша спроба визначається кортежем received_at, ingress_id, submission_id.

Поля: `event_id: id`, `task_id: id`, `entry_id: id`, `earliest_correct_submission_id: id`.


### TaskScore · task_scores

Учасник 3. Первинний ключ `task_id`. Один рядок на завдання; за 0 розв’язань обидва посилання NULL. Оновлюється разом із Solve та станом спроби.

Поля: `task_id: id`, `event_id: id`, `unique_solves: n`, `winner_entry_id: id?`, `first_submission_id: id?`, `ordinary_value: n`, `revision: n`.


### LeaderboardSnapshot · leaderboard_snapshots

Учасник 3. Первинний ключ `snapshot_id`. UNIQUE(event_id,version). Усі рядки готові перед публікацією version; фінальна публікація одноразова на подію.

Поля: `snapshot_id: id`, `event_id: id`, `version: positive`, `built_at: utc`, `final: bool`, `status: SnapshotStatus`.


### LeaderboardSnapshotRow · leaderboard_snapshot_rows

Учасник 3. Первинний ключ `snapshot_id, entry_id`. FK snapshot_id → leaderboard_snapshots. Індекс (snapshot_id,rank,entry_id). Збережене ім’я стабільне в межах версії.

Поля: `snapshot_id: id`, `entry_id: id`, `display_name: text`, `points: n`, `firsts: n`, `solves: n`, `rank: positive`.


### AuditRecord · audit_records

Учасник 1. Первинний ключ `audit_id`. Визначення схеми веде учасник 1. Інші пишуть через єдиний AuditWriter. Тіла відповідей, сесії та секрети вилучаються.

Поля: `audit_id: id`, `actor_id: id?`, `event_id: id?`, `action: AuditAction`, `object_id: id?`, `occurred_at: utc`, `request_id: id`.


### Назви критичних індексів та обмежень

| Назва | Сигнатура |
| --- | --- |
| `uq_memberships_event_user` | memberships(event_id,user_id) — реалізується PK |
| `uq_submissions_event_author_key` | submissions(event_id,author_id,idempotency_key) |
| `uq_solves_task_entry` | solves(task_id,entry_id) — реалізується PK |
| `uq_snapshots_event_version` | leaderboard_snapshots(event_id,version) |
| `ix_submissions_pending` | submissions(retry_at,received_at,submission_id) WHERE status = pending |
| `ix_submissions_entry_time` | submissions(event_id,entry_id,received_at) |
| `ix_snapshot_rows_page` | leaderboard_snapshot_rows(snapshot_id,rank,entry_id) |


## 6. Класи, екземпляри та виклики

У шляхах опущено корінь пакета competition_engine/. contracts/ усередині Python-пакета містить типи виконання, коренева contracts/ у Git містить описи OpenAPI та JSON Schema. tests/ відраховується від кореня репозиторію. Позначка «спільний» означає погоджений тип або адаптер. Публічні HTTP-обробники мають імена operationId з розділу 9.


### Учасник 1 · каталог

**SessionService** · `catalog/auth.py` · об’єкт `session_service`. Автентифікація й перевірка ролі; приватний сервіс використовує сховище сесій.  
`authenticate(login, password) -> SessionView` · `resolve_user(session_token) -> User` · `revoke_session(session_id) -> None`

**EventService** · `catalog/events.py` · об’єкт `event_service`. Життєвий цикл події, незмінні правила опублікованої версії.  
`create_event(owner_id, data) -> Event` · `publish_event(event_id, owner_id) -> Event` · `update_event(event_id, owner_id, data) -> Event`

**EntryService** · `catalog/entries.py` · об’єкт `entry_service`. Особиста участь і команди.  
`register_entry(event_id, user_id, data) -> EntryRegistration` · `leave_entry(event_id, user_id) -> None`

**TaskCatalog** · `catalog/tasks.py` · об’єкт `task_catalog`. Каталог, редагування та попередній перегляд.  
`list_tasks(event_id, user_id, at) -> TaskCards` · `get_task(task_id, user_id, at) -> TaskDetail` · `save_task(event_id, owner_id, data) -> TaskAdminView`

**CatalogAccessService** · `catalog/access.py` · об’єкт `catalog_access`. Реалізує CatalogAccessPort. Читає прогрес через ProgressPort.  
`resolve_access(task_id, author_id, received_at) -> TaskAccessContext`

**AttachmentService** · `catalog/files.py` · об’єкт `attachment_service`. Контроль доступу та робота з приватним сховищем.  
`store_attachment(task_id, owner_id, file) -> AttachmentView` · `issue_link(task_id, attachment_id, user_id, at) -> AttachmentLink`

**AuditWriter** · `catalog/audit.py` · об’єкт `audit_writer`. Журнал змін у транзакції власника операції.  
`record(action, object_id, actor_id, event_id, request_id, tx) -> None`

**ModuleRegistry** · `catalog/modules.py` · об’єкт `module_registry`. Реєстрація довірених реалізацій і схем параметрів.  
`get_module(module_key, version) -> CompetitionModule` · `list_modules() -> Modules`

**TaskConfigReader** · `catalog/access.py` · об’єкт `task_config_reader`. Внутрішній доступ до закріпленого еталона модуля. Учасник 2 підставляє FixtureTaskConfigReader.  
`get_config(task_id, config_version) -> StoredTaskConfig`


### Учасник 2 · приймання

**ReceiptClockMiddleware** · `intake/ingress.py` · об’єкт `receipt_clock`. Мітка сервера після повного отримання тіла, до очікування БД; дані в request.state.  
`capture_received_at(request) -> datetime`

**SubmissionService** · `intake/submissions.py` · об’єкт `submission_service`. Дедлайн, квитанція, повтори, приватність і реєстрація.  
`accept_submission(task_id, author_id, answer, idempotency_key, received_at, ingress_id, ingress_run_id) -> SubmissionReceipt` · `get_submission(submission_id, viewer_id) -> SubmissionView`

**SubmissionRepository** · `intake/repository.py` · об’єкт `submission_repo`. Довговічна черга PostgreSQL і ключ повтору.  
`find_by_key(event_id, author_id, idempotency_key, tx) -> Optional[Submission]` · `insert_submission(submission, tx) -> Submission` · `claim_pending(batch_size, tx) -> list[Submission]`

**VerificationWorker** · `intake/worker.py` · об’єкт `verification_worker`. Перевірка, обмежені повтори та транзакційна передача факту в залік.  
`run_batch(batch_size) -> int` · `process_submission(submission, tx) -> None`

**IngressTracker** · `intake/ingress.py` · об’єкт `ingress_tracker`. Облік активних приймань до видання дозволу на фіналізацію.  
`start_run(event_id, ingress_id) -> IngressRun` · `drain_run(ingress_run_id) -> None`

**ExactFlagChecker** · `modules/ctf/checker.py` · об’єкт `flag_checker`. Нормалізація та порівняння підготовлених відбитків. check отримує PreparedAnswer.  
`prepare_answer(answer, task_config) -> PreparedAnswer` · `check(answer, task_config) -> bool`


### Учасник 3 · залік

**CtfScoringPolicy** · `modules/ctf/scoring.py` · об’єкт `ctf_scoring`. Версійована політика динамічної вартості.  
`score(unique_solves, is_first, scoring_config) -> int`

**ScoreLedger** · `scoring/ledger.py` · об’єкт `score_ledger`. Реалізує CheckedFactSink і ProgressPort. Блокування на рівні завдання.  
`apply_checked(fact, tx) -> ApplyResult` · `get_solved_tasks(event_id, entry_id) -> SolvedTaskSet`

**LeaderboardPublisher** · `scoring/publisher.py` · об’єкт `leaderboard_publisher`. Знімок БД, повна копія в Redis, потім покажчик.  
`publish_snapshot(event_id, final) -> LeaderboardSnapshot`

**LeaderboardReader** · `scoring/query.py` · об’єкт `leaderboard_reader`. Зчитує одну готову версію з Redis або БД.  
`get_page(event_id, page, version=None) -> LeaderboardPage`

**EventFinalizer** · `scoring/finalize.py` · об’єкт `event_finalizer`. Перевіряє бар’єр вузлів і чергу, публікує фінальну версію.  
`try_finalize(event_id) -> bool`


### Спільні контракти й тестові реалізації

**CatalogAccessPort** · `contracts/ports.py` · об’єкт `catalog_access`. Контракт частин 1 і 2.  
`resolve_access(task_id, author_id, received_at) -> TaskAccessContext`

**CheckedFactSink** · `contracts/ports.py` · об’єкт `checked_fact_sink`. Контракт частин 2 і 3.  
`apply_checked(fact, tx) -> ApplyResult`

**ProgressPort** · `contracts/ports.py` · об’єкт `progress_reader`. Контракт частин 3 і 1.  
`get_solved_tasks(event_id, entry_id) -> SolvedTaskSet`

**CompetitionModule** · `contracts/modules.py` · об’єкт `competition_module`. Контракт довіреного тематичного модуля та схема config_schema. Для CTF перевірка й залік мають різних власників.  
`prepare_answer(answer, task_config) -> PreparedAnswer` · `check(answer, task_config) -> bool` · `score(unique_solves, is_first, scoring_config) -> int`

**CtfModule** · `modules/ctf/module.py` · об’єкт `ctf_module`. Адаптер поєднує ExactFlagChecker і CtfScoringPolicy під ключем ctf.  
`prepare_answer(answer, task_config) -> PreparedAnswer` · `check(answer, task_config) -> bool` · `score(unique_solves, is_first, scoring_config) -> int`

**FixtureTaskConfigReader** · `tests/doubles.py` · об’єкт `fixture_config_reader`. Створює приватну CTF-конфігурацію з демоданих.  
`get_config(task_id, config_version) -> StoredTaskConfig`

**FixtureCatalogAccess** · `tests/doubles.py` · об’єкт `fixture_catalog_access`. Тестовий адаптер для приймання.  
`resolve_access(task_id, author_id, received_at) -> TaskAccessContext`

**RecordingFactSink** · `tests/doubles.py` · об’єкт `recording_fact_sink`. Тестовий приймач для перевірки полів і порядку виданих фактів.  
`apply_checked(fact, tx) -> ApplyResult`

**FixtureProgressReader** · `tests/doubles.py` · об’єкт `fixture_progress_reader`. Тестовий прогрес для каталогу.  
`get_solved_tasks(event_id, entry_id) -> SolvedTaskSet`

**Transaction** · `contracts/transaction.py` · об’єкт `tx`. Спільний тип одиниці роботи; SQL-сесію передає власник транзакції. Обробник заліку не викликає commit.  
`commit() -> None` · `rollback() -> None`


## 7. Спільні змінні й значення станів

| Назва | Тип | Значення |
| --- | --- | --- |
| `received_at` | datetime UTC | час повного приймання на довіреному API |
| `checked_at` | datetime UTC \| None | час завершення перевірки |
| `at` | datetime UTC | час оцінки видимості в каталозі |
| `author_id` | ID User | хто натиснув кнопку |
| `entry_id` | ID Entry | кому належить залік |
| `viewer_id` | ID User | хто читає приватну спробу |
| `owner_id` | ID User | власник події |
| `user_id` | ID User | особа незалежно від ролі |
| `ingress_id` | str | стабільний код вузла A або B |
| `ingress_run_id` | str | конкретний запуск вузла для даної події |
| `idempotency_key` | str | ключ повтору однієї операції |
| `request_id` | str | окреме HTTP-звернення для журналу |
| `fingerprint` | bytes | відбиток канонічного запиту до перевірки на повтор |
| `answer` | str / PreparedAnswer | ввід форми або підготовлений аргумент check згідно з типом |
| `task_config` | private config | незмінна конфігурація версії модуля |
| `scoring_config` | ScoringConfig | параметри політики для завдання |
| `fact` | CheckedSubmission | перевірена спроба |
| `tx` | Transaction | поточна транзакція PostgreSQL |
| `is_first` | bool | цей entry є поточним переможцем завдання |
| `unique_solves` | int | кількість різних entry для завдання |
| `earliest_key` | tuple[datetime,str,str] | порядок за received_at, ingress_id, submission_id |
| `ordinary_value` | int | поточна вартість для решти учасників |
| `first_points` | int | повна винагорода першого |
| `base_points` | int | початкова вартість для другого |
| `decay` | int | зменшення на наступне унікальне розв’язання |
| `floor` | int | нижня межа |
| `points` | int | сума балів entry у знімку |
| `firsts` | int | кількість first blood у знімку |
| `solves` | int | кількість розв’язаних завдань entry у знімку |
| `rank` | int | спортивне місце 1,2,2,4 |
| `revision` | int | ревізія заліку завдання |
| `config_version` | int | опублікована версія правил |
| `version` | int / str | номер знімка рейтингу або версія плагіна згідно з моделлю |
| `status_url` | URI | адреса читання квитанції |
| `page_size` | int | 50 за базовим профілем |
| `batch_size` | int | ліміт спроб у пакеті worker |
| `run_id` | str | ідентифікатор експерименту k6 |
| `session_token` | str | секрет із cookie; не журналюється |
| `data` | typed DTO | вхідна модель конкретного методу |


### Переліки

| Тип | Дозволені значення |
| --- | --- |
| `EventMode` | `individual`, `team` |
| `EntryKind` | `individual`, `team` |
| `EventState` | `draft`, `scheduled`, `live`, `finalizing`, `finished` |
| `UnlockRule` | `at_start`, `after_solve`, `at_time` |
| `SubmissionStatus` | `pending`, `incorrect`, `correct`, `already_solved`, `processing_error` |
| `ReasonCode` | `unauthenticated`, `forbidden`, `not_found`, `event_not_open`, `event_closed`, `task_locked`, `key_conflict`, `invalid_input`, `service_unavailable`, `registration_closed`, `invalid_prerequisite`, `invalid_transition`, `quota_exceeded` |
| `RegistrationAction` | `individual`, `create_team`, `join_team` |
| `AttachmentStatus` | `staged`, `ready`, `failed` |
| `SnapshotStatus` | `building`, `ready` |
| `AccessStatus` | `open`, `locked` |
| `IngressStatus` | `accepting`, `draining`, `drained` |
| `AccountRole` | `organizer`, `participant` |
| `AuditAction` | `event_created`, `event_published`, `event_edited`, `task_saved`, `attachment_saved`, `team_joined`, `attempt_requeued`, `event_finalized` |

Статус processing_error блокує фіналізацію до повторної успішної обробки. already_solved означає правильну повторну спробу того самого entry. correct у перевіреному факті залишається true. Хибна спроба має incorrect. Годинник і результат перевірки — окремі поля.


## 8. Об’єкти на межах і HTTP-моделі

JSON Schema у contracts/types.schema.json є точним описом вкладених об’єктів, null і обов’язковості. У списку нижче знак ? після імені означає, що поле можна пропустити; тип із | null допускає значення null.

**ScoringConfig** — `first_points: integer`, `base_points: integer`, `decay: integer`, `floor: integer`. Бали CTF. floor ≤ base_points, first_points ≥ base_points. Поля фіксуються при публікації.

**CheckedSubmission** — `event_id: string`, `task_id: string`, `entry_id: string`, `submission_id: string`, `ingress_id: string`, `received_at: date-time`, `correct: boolean`. Внутрішній факт після перевірки. Поля дослівно відповідають checked_facts у прикладі ТЗ.

**TaskAccessContext** — `event_id: string`, `task_id: string`, `entry_id: string`, `author_id: string`, `start_at: date-time`, `end_at: date-time`, `access_status: AccessStatus`, `module_key: string`, `checker_type: string`, `checker_version: string`, `config_version: integer`. Приватний результат перевірки прав та передумов на received_at.

**SolvedTaskSet** — `event_id: string`, `entry_id: string`, `solved_tasks: list[string]`. Читається з транзакційно підтверджених solves до публікації рейтингу.

**LoginRequest** — `login: string`, `password: string`.

**SessionView** — `user_id: string`, `public_name: string`, `role: AccountRole`, `timezone: string`.

**ZoneUpdate** — `timezone: string`.

**EventCreate** — `title: string`, `description: string`, `timezone: string`, `start_at: date-time`, `end_at: date-time`, `mode: EventMode`, `module_key: string`.

**EventEdit** — `title?: string`, `description?: string`, `timezone?: string`, `start_at?: date-time`, `end_at?: date-time`, `mode?: EventMode`, `module_key?: string`.

**EventView** — `event_id: string`, `title: string`, `description: string`, `start_at: date-time`, `end_at: date-time`, `timezone: string`, `mode: EventMode`, `state: EventState`, `module_key: string`, `config_version: integer`, `module_version: string`.

**TrackInput** — `title: string`.

**TrackView** — `track_id: string`, `event_id: string`, `title: string`.

**TaskWrite** — `track_id: string`, `title: string`, `statement: string`, `checker_type: string`, `checker_version: string`, `checker_config: CheckerInput`, `scoring_config: ScoringConfig`, `unlock_rule: UnlockRule`, `opens_at?: date-time | null`, `prerequisite_task_id?: string | null`. Вбудований CTF та числовий приклад використовують CheckerInput; новий модуль публікує свою схему через ModuleRegistry і розширює варіанти checker_config.

**CheckerInput** — `expected_answer: string`, `absolute_tolerance?: string`. Демонстраційний CTF і числовий checker приймають еталон як текст; схема параметрів модуля задає його інтерпретацію.

**TaskTextEdit** — `title?: string`, `statement?: string`.

**ModuleView** — `module_key: string`, `version: string`, `checker_types: list[string]`, `config_schema: SchemaDocument`.

**SchemaDocument** — динамічна JSON Schema зареєстрованого модуля. JSON Schema, яку зареєстрований модуль повертає для форми налаштувань.

**EntryRequest** — `action: RegistrationAction`, `display_name?: string`, `invite_code?: string`.

**EntryView** — `entry_id: string`, `event_id: string`, `kind: EntryKind`, `display_name: string`.

**EntryRegistration** — `entry: EntryView`, `invite_code?: string`. Код повертається лише творцю команди в приватній відповіді.

**AttachmentView** — `attachment_id: string`, `file_name: string`, `size_bytes: integer`.

**AttachmentLink** — `download_url: uri-reference`, `expires_at: date-time`.

**TaskCard** — `event_id: string`, `task_id: string`, `title: string`, `unlock_rule: UnlockRule`, `opens_at?: date-time | null`, `prerequisite_task_id?: string | null`, `access_status: AccessStatus`, `unique_solves: integer`, `ordinary_value: integer`.

**TaskDetail** — `card: TaskCard`, `statement?: string`, `attachments?: list[AttachmentView]`, `is_solved: boolean`. Для закритого завдання відповідь містить картку з причиною. Умова та перелік файлів доступні після відкриття.

**TaskAdminView** — `task_id: string`, `event_id: string`, `track_id: string`, `title: string`, `statement: string`, `unlock_rule: UnlockRule`, `opens_at?: date-time | null`, `prerequisite_task_id?: string | null`, `checker_type: string`, `checker_version: string`, `scoring_config: ScoringConfig`.

**SubmissionCreate** — `answer: string`. Публічне тіло запиту учасника. entry_id і серверні мітки визначає бекенд.

**SubmissionReceipt** — `id: string`, `received_at: date-time`, `status: SubmissionStatus`, `status_url: uri-reference`. id — публічне ім’я submission_id у квитанції ТЗ.

**SubmissionView** — `id: string`, `task_id: string`, `entry_id: string`, `author_id: string`, `received_at: date-time`, `status: SubmissionStatus`.

**LeaderboardRow** — `entry_id: string`, `display_name: string`, `points: integer`, `firsts: integer`, `solves: integer`, `rank: integer`.

**LeaderboardPage** — `event_id: string`, `version: integer`, `built_at: date-time`, `final: boolean`, `page: integer`, `page_size: integer`, `total_entries: integer`, `rows: list[LeaderboardRow]`.

**EventMonitor** — `event_id: string`, `pending_count: integer`, `processing_error_count: integer`, `oldest_pending_at: date-time | null`, `latest_snapshot_at: date-time | null`.

**HealthView** — `status: string`.

**ErrorResponse** — `reason_code: ReasonCode`, `message: string`, `request_id: string`.

**Events** — `items: list[EventView]`.

**Modules** — `items: list[ModuleView]`.

**TaskCards** — `items: list[TaskCard]`.

**MySubmissions** — `items: list[SubmissionView]`.

**ApplyResult** — `new_solve: boolean`, `winner_changed: boolean`, `unique_solves: integer`. Для хибного факту обидві ознаки false. Дані про новий залік належать транзакції worker.

**PreparedCtfAnswer** — `checker_type: schema`, `checker_version: string`, `key_version: string`, `digest: string`. Приватне представлення підготовленої CTF-відповіді. В інших типів власна схема.

**PreparedNumericAnswer** — `checker_type: schema`, `checker_version: string`, `value: string`. Канонічне десяткове число у приватній черзі.

**PreparedAnswer** — один із типів `PreparedCtfAnswer`, `PreparedNumericAnswer`.

**CtfTaskConfig** — `task_id: string`, `module_key: string`, `module_version: string`, `checker_type: schema`, `checker_version: string`, `config_version: integer`, `reference_digest: string`, `key_version: string`, `scoring_config: ScoringConfig`. Приватна конфігурація демонстраційного CTF; еталонний відбиток у відповідь API не входить.

**NumericTaskConfig** — `task_id: string`, `module_key: string`, `module_version: string`, `checker_type: schema`, `checker_version: string`, `config_version: integer`, `expected_value: string`, `absolute_tolerance: string`, `scoring_config: ScoringConfig`. Приватна конфігурація числового прикладу. Числа передаються як десятковий текст.

**StoredTaskConfig** — один із типів `CtfTaskConfig`, `NumericTaskConfig`.


## 9. HTTP та URL

Кореневі маршрути узгоджені з ТЗ. JSON API використовує сесію competition_session. Запити зі зміною стану в активній сесії містять X-CSRF-Token. Для HTML-форм та сама перевірка виконується при перетворенні форми в команду. Для каталогу учасник повинен бути зареєстрований у події. owner означає організатора-власника, user — автентифіковану особу з предметною перевіркою, public — публічне читання або вхід; probe — внутрішня перевірка стану.

| Метод і маршрут | Обробник | Вхід → вихід | Код / доступ |
| --- | --- | --- | --- |
| `POST /sessions` | `create_session` | LoginRequest → SessionView | 201 / public |
| `DELETE /sessions/current` | `delete_session` | — → — | 204 / user |
| `PATCH /me` | `update_timezone` | ZoneUpdate → SessionView | 200 / user |
| `GET /modules` | `list_modules` | — → Modules | 200 / organizer |
| `GET /events` | `list_events` | — → Events | 200 / public |
| `POST /events` | `create_event` | EventCreate → EventView | 201 / organizer |
| `GET /events/{event_id}` | `get_event` | — → EventView | 200 / public |
| `PATCH /events/{event_id}` | `update_event` | EventEdit → EventView | 200 / owner |
| `POST /events/{event_id}/publish` | `publish_event` | — → EventView | 200 / owner |
| `POST /events/{event_id}/tracks` | `create_track` | TrackInput → TrackView | 201 / owner |
| `POST /events/{event_id}/tasks` | `create_task` | TaskWrite → TaskAdminView | 201 / owner |
| `PUT /tasks/{task_id}` | `replace_draft_task` | TaskWrite → TaskAdminView | 200 / owner |
| `PATCH /tasks/{task_id}` | `edit_task_text` | TaskTextEdit → TaskAdminView | 200 / owner |
| `GET /tasks/{task_id}/preview` | `preview_task` | — → TaskAdminView | 200 / owner |
| `POST /events/{event_id}/entries` | `register_entry` | EntryRequest → EntryRegistration | 201 / user |
| `DELETE /events/{event_id}/entries/me` | `leave_entry` | — → — | 204 / user |
| `GET /events/{event_id}/tasks` | `list_tasks` | — → TaskCards | 200 / user |
| `GET /tasks/{task_id}` | `get_task` | — → TaskDetail | 200 / user |
| `POST /tasks/{task_id}/attachments` | `upload_attachment` | multipart → AttachmentView | 201 / owner |
| `POST /tasks/{task_id}/attachments/{attachment_id}/link` | `issue_attachment_link` | — → AttachmentLink | 200 / user |
| `POST /tasks/{task_id}/submissions` | `submit_answer` | SubmissionCreate → SubmissionReceipt | 202 / user |
| `GET /submissions/{submission_id}` | `get_submission` | — → SubmissionView | 200 / user |
| `GET /events/{event_id}/submissions/me` | `list_my_submissions` | — → MySubmissions | 200 / user |
| `POST /submissions/{submission_id}/requeue` | `requeue_submission` | — → SubmissionView | 202 / owner |
| `GET /events/{event_id}/monitor` | `get_event_monitor` | — → EventMonitor | 200 / owner |
| `GET /events/{event_id}/leaderboard` | `get_leaderboard` | — → LeaderboardPage | 200 / public |
| `GET /health/live` | `get_liveness` | — → HealthView | 200 / probe |
| `GET /health/ready` | `get_readiness` | — → HealthView | 200 / probe |

У POST подання 202 означає створену квитанцію, 200 — повтор. GET рейтингу приймає page та version. За відсутності опублікованого знімка, невідомої версії чи об’єкта повертається 404 not_found; це відрізняється від готового знімка з нулем рядків. Доступ до закритого файла й закритого рівня не видається через прямий URL.

Коди помилок: 401 unauthenticated; 403 forbidden; 404 not_found; 409 event_not_open, event_closed, task_locked, key_conflict, registration_closed або invalid_transition; 422 invalid_input або invalid_prerequisite; 413 quota_exceeded; 503 service_unavailable. Тіло — ErrorResponse. Готовність API для приймання перевіряє досяжність БД.


## 10. Назви в інтерфейсі та інфраструктурі

| Сторінка | Шаблон |
| --- | --- |
| `event_form` | `templates/catalog/event_form.html` |
| `event_detail` | `templates/catalog/event_detail.html` |
| `task_detail` | `templates/catalog/task_detail.html` |
| `organizer_dashboard` | `templates/catalog/organizer_dashboard.html` |
| `submission_history` | `templates/intake/submission_history.html` |
| `leaderboard_page` | `templates/scoring/leaderboard_page.html` |

| HTML id форми | Імена полів або технічний параметр |
| --- | --- |
| `event-form` | title, description, timezone, start_at, end_at, mode, module_key |
| `task-form` | track_id, title, statement, checker_type, checker_version, unlock_rule, opens_at, prerequisite_task_id, expected_answer |
| `entry-form` | action, display_name, invite_code |
| `submission-form` | answer; заголовок Idempotency-Key береться з idempotency_key поточної логічної спроби |
| `attachment-form` | file |

| Сервіс Compose | Відповідальність |
| --- | --- |
| `gateway` | Nginx, єдина HTTP-адреса |
| `api-a` | FastAPI; INGRESS_ID=A |
| `api-b` | FastAPI; INGRESS_ID=B |
| `worker` | VerificationWorker |
| `publisher` | LeaderboardPublisher і EventFinalizer |
| `postgres` | джерело істини та черга |
| `redis` | копії опублікованих знімків |
| `files` | приватне S3-сумісне сховище |
| `migrate` | одноразове застосування міграцій |
| `seed` | одноразові демодані |
| `k6` | генератор навантаження на тестовому профілі |

| Ключ конфігурації | Значення / призначення |
| --- | --- |
| `DATABASE_URL` | адреса БД |
| `REDIS_URL` | адреса кешу |
| `S3_ENDPOINT_INTERNAL` | адреса для запису з API |
| `S3_ENDPOINT_PUBLIC` | адреса, для якої підписується посилання браузера |
| `S3_BUCKET` | competition-assets |
| `S3_ACCESS_KEY` | ключ доступу зі сховища секретів середовища |
| `S3_SECRET_KEY` | секрет сховища |
| `FLAG_HMAC_KEY` | ключ перевірки CTF |
| `FLAG_HMAC_KEY_VERSION` | версія ключа для закріпленої конфігурації |
| `REQUEST_HMAC_KEY` | окремий ключ для fingerprint |
| `SESSION_SECRET` | секрет сесій |
| `INGRESS_ID` | A або B; задається для API |
| `WORKER_BATCH_SIZE` | початково 16 |
| `WORKER_MAX_RETRIES` | початково 3 |
| `PUBLISH_INTERVAL_MS` | початково 1000 |
| `LEADERBOARD_PAGE_SIZE` | 50 |
| `ATTACHMENT_LINK_TTL_S` | 300; обмежити дедлайном |
| `ATTACHMENT_MAX_BYTES` | ліміт організаторського вкладення |
| `SUBMISSION_MAX_BYTES` | ліміт тіла спроби |
| `DB_POOL_SIZE` | окремо за роллю процесу |
| `DEPLOYMENT_PROFILE` | catalog / intake / scoring / integrated |

| Константа профілю | Стартове значення |
| --- | --- |
| `DEFAULT_LEADERBOARD_PAGE_SIZE` | 50 |
| `DEFAULT_ATTACHMENT_LINK_TTL_S` | 300 |
| `DEFAULT_CTF_FIRST_POINTS` | 120 |
| `DEFAULT_CTF_BASE_POINTS` | 100 |
| `DEFAULT_CTF_DECAY` | 1 |
| `DEFAULT_CTF_FLOOR` | 1 |

| Ресурс | Шаблон ключа |
| --- | --- |
| latest | `competition:leaderboard:{event_id}:latest` |
| page | `competition:leaderboard:{event_id}:v:{version}:p:{page}` |
| bucket_object | `events/{event_id}/tasks/{task_id}/{attachment_id}` |

| Метрика | Що рахуємо |
| --- | --- |
| `competition_submissions_received_total` | після успішного COMMIT нового подання |
| `competition_submission_retries_total` | повтор із наявною квитанцією |
| `competition_receipt_seconds` | час від запиту до квитанції |
| `competition_pending_submissions` | поточна довжина черги |
| `competition_oldest_pending_seconds` | вік найдавнішої незавершеної спроби |
| `competition_leaderboard_lag_seconds` | затримка готовності знімка для нової підтвердженої зміни |
| `competition_download_bytes_total` | фактично передані байти |
| `competition_download_ttfb_seconds` | час до першого байта з боку тестового клієнта |
| `competition_technical_errors_total` | мережеві помилки та відмови сервісів згідно з місцем спостереження |
| `competition_snapshot_cache_hits_total` | читання сторінки з Redis |
| `competition_snapshot_cache_misses_total` | перехід до PostgreSQL |
| `competition_failover_seconds` | фактичне вікно відмови експерименту P4 |

Мітки метрик мають обмежені множини значень, наприклад ingress_id, outcome та scenario. Ідентифікатори запитів потрапляють у структуровані логи. Для P1–P4 додаємо git_commit, run_id, target_rate, achieved_rate, dropped_iterations, p95_receipt_ms і drain_seconds у підсумок прогону.


## 11. Як почати роботу паралельно

| Профіль | Власна перевірка |
| --- | --- |
| `catalog` | P1; T01–T04 й контрольні дані доступу |
| `intake` | P2; T04, T05 (отримання часу), T08, T09 |
| `scoring` | P3; T03, T05 (порядок заліку), T06, T07, T10, T12 |
| `integrated` | P4; T03, T05, T08–T12. T11 перевіряє інший модуль. |

Тестовий ланцюжок із ТЗ: S2 → S1 → S3 → S4 → S5. S1 прийнято до S2. Перший переможець уточнюється до G1. S3 є другим правильним поданням G2, S4 — неправильним поданням G3. Після S5 маємо лише три розв’язання, бали 120/99/99, місця 1/2/2 і суму 318. Повтор на HTTP-рівні повертає ту саму квитанцію. Незалежний зарахований прапор відкриває наступне завдання команді навіть за відставання публічного рейтингу.

Від кореня комплекту перевірка контрактів: python -m pip install "jsonschema[format]>=4.18,<5", потім python tools/check_contracts.py. Перший розробник бере catalog_cases, другий — submit_cases і deadline_cases, третій — checked_facts та expected_after_each_fact. Файл Boundary_Examples.json містить готові чотири об’єкти для підмін. Команди запуску повного застосунку додасть команда на етапі реалізації.


### Відкриті параметри та супровід

| Рішення ТЗ | Значення базового профілю |
| --- | --- |
| D-01 | floor=1 для демонстрації |
| D-02 | Збіг received_at: ingress_id, submission_id. Повний збіг рейтингу: спільне місце. |
| D-04 | Базовий профіль фіксує склад і закриває реєстрацію на старті. |
| D-05 | Значення таймерів, ліміти та SLO підлягають калібруванню. |

До першої інтеграції кожен компонент використовує типи з цього комплекту. Зміна назви загального поля супроводжується одним оновленням types.schema.json, openapi.json, names.json, цього словника й контрольного прикладу з командною перевіркою сумісності. Формат фікстури базового ТЗ має окрему версію 0.2.

Формати контрактів та довідка: [OpenAPI 3.1.1](https://spec.openapis.org/oas/v3.1.1.html), [JSON Schema 2020-12](https://json-schema.org/draft/2020-12), [PostgreSQL SELECT та блокування](https://www.postgresql.org/docs/current/sql-select.html).
