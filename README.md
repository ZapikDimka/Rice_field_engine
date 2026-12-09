# Rice field engine — каталог, приймання та рейтинг

**Повний проєкт:** `compose.integrated.yaml` запускає каталог, два вузли приймання, worker, рейтинг та приватне файлове сховище за одним Nginx. [Запуск і демовхід](docs/integrated.md). Автономні профілі `catalog`, `intake` і `scoring` призначені для окремих експериментів, а не для запуску всього змагання.

**Відкрити фронтенд на Windows** (з кореня проєкту, запущений Docker Desktop):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools/start_frontend.ps1
Start-Process 'http://127.0.0.1:18780/ui'
```

Каталог і рейтинг доступні без входу. Демовхід: `u1`–`u4` — учасники, `org` — організатор; локальний пароль у `.runtime/frontend/compose.env` (`DEMO_PASSWORD`). Скрипт не змінює вашу `.env`. [Сторінки, сценарії та зупинка демо](docs/integrated.md#браузерний-інтерфейс).

**Для захисту:** [сценарій показу числового турніру T11 та порівняння P2](docs/defense.md). CTF і числові події користуються спільними маршрутами, worker-ом, командним/особистим прогресом і рейтингом.

**Один навантажувальний тест усього стенда** (PowerShell, Docker Desktop):

```powershell
py -3.12 -X utf8 load/integrated.py
```

Команда сама створює ізольований Compose-проєкт, завантажує матеріали, реєструє учасників, запускає k6, звіряє квитанції з фінальним рейтингом і прибирає лише свої контейнери й томи. [Режими тесту, пороги та читання звіту](load/INTEGRATED.md).

Перевірений запуск: [звіт, графік черги та CPU/RAM](load/results/20261209T204021Z-c3080de3/report.md) · [повна статистика](load/results/20261209T204021Z-c3080de3/summary.json). Під час зупинки одного API Nginx перевів запити на другий; клієнтських мережевих помилок і HTTP 5xx не було. Усі 1 205 квитанцій збіглися з журналом.

**Виміряна місткість:** [шість інтегрованих прогонів і межа за SLO](load/results/capacity-20261209T211354Z-3e3090/report.md). На цьому ноутбуці для міксу 60/30/10 підтверджено **60 операцій/с у 3 із 3 вікон**. Наступна перевірена сходинка, 70 оп./с, не пройшла. Повтор: `py -3.12 -X utf8 load/capacity.py`. [Дедлайн, SIGKILL та відновлення даних із томів](load/INTEGRATED.md#перевірка-аварії-та-граничного-часу).

## Залік і публічний рейтинг

Профіль `scoring` — автономний внесок учасника 3. FastAPI читає незмінні сторінки, PostgreSQL зберігає спроби, залік і версії, Redis — відновлювану копію. HTTP-приймання відповідей, перевірника прапорів, автентифікації та каталогу в цьому профілі немає. `tests/profile/` — єдине джерело підмін зовнішньої схеми та її демонстраційних станів. `contracts/`, `examples/` і `tools/check_contracts.py` — офіційні матеріали; додаткове завантаження вхідних файлів не потрібне.

Профіль учасника 2 (`intake`) запускається окремо: `docker compose -p rice-intake -f compose.intake.yaml up -d --build`. Для запуску Python поза Docker приклад змінних — `.env.intake.example`. Не використовуйте одну БД для обох автономних профілів: worker працює з асинхронною SQLAlchemy-сесією і тестовим приймачем фактів, а `ScoreLedger` — із синхронною транзакцією psycopg. Злиття гілок не під’єднує реальний каталог чи залік до worker.

## Старт із чистої копії (PowerShell)

Потрібні Docker Desktop з Linux containers і Docker Compose. Для драйвера P3 також потрібен Python 3.12+. З кореня:

```powershell
if (!(Test-Path .env)) { "SCORING_DB_PASSWORD=$([guid]::NewGuid().ToString('N'))" | Set-Content .env -Encoding ascii }
$p = 'rice-p3-demo'
$c = @('compose','-p',$p,'--profile','scoring')
docker @c build migrate

docker @c up -d api-a api-db publisher
docker @c logs seed
Start-Process 'http://127.0.0.1:18763/events/E1/leaderboard/view'
Invoke-RestMethod 'http://127.0.0.1:18763/events/E1/leaderboard?page=1'
```

Схема і seed виконуються до старту API. Повторний `docker @c run --rm --no-deps seed` не подвоює фактів. Якщо порт зайнятий, до `up` задайте `$env:SCORING_PORT='18764'` і замініть порт в URL. PostgreSQL, Redis та контрольний `api-db` не публікують портів хоста. Обидва HTTP-вузли P3 використовують той самий образ, по 1 CPU та однаковий розмір пулу. `LEADERBOARD_PAGE_SIZE=50`, `PUBLISH_INTERVAL_MS=1000` — типові значення; міняйте для нового прогону, не всередині порівняння. `docker @c down` зупиняє лише цей стенд і зберігає том. Не використовуйте `down -v` для стенда, чиї дані потрібні.

Docker цього хоста вичерпав стандартний пул адрес. Стенд використовує ізольований `10.253.72.0/24`, одноразові тести — `10.253.73.0/24`. Якщо вони зайняті, вкажіть вільні `SCORING_SUBNET` та `SCORING_TEST_SUBNET`. Чужі мережі видаляти не потрібно.

## Контрольний ланцюжок та тести

```powershell
# Без очищення E1: нова демонстраційна подія, той самий порядок і правила.
$e = 'demo-' + [guid]::NewGuid().ToString('N').Substring(0,8)
docker @c run --rm --no-deps seed python -m tests.profile.demo --event $e --elapsed
Start-Process "http://127.0.0.1:18763/events/$e/leaderboard/view"
docker @c exec -T api-a python -m competition_engine.scoring.reconcile $e
# Контракти, unit та integration окремими запусками, свіжа БД і Redis, без порту хоста.
powershell -NoProfile -ExecutionPolicy Bypass -File tools/test_scoring.ps1
```

`--elapsed` пересуває **тільки часову шкалу фікстури** так, щоб її дедлайн вже минув. Правила production-фіналізатора не змінюються. Демонстрація показує вихід `apply_checked`, прогрес після commit, перехід G2 → G1 і бали після кожного факту. `version` фіксує сторінки; без версії F5 запитує актуальну. Готова порожня версія дає HTTP 200 з `rows: []`, відсутній знімок чи версія — 404 `not_found`.

## Повтор P3 та звірка P4

```powershell
py -3.12 load/p3.py --project $p
# Фактичне вимкнення і відновлення тільки Redis у цьому проєкті; не одночасно з P3.
py -3.12 tools/verify_cache.py --project $p --event $e
# Автономна перевірка після відновлення власного стенда (не тест відмови intake).
docker @c restart postgres redis
docker @c up -d --wait postgres redis
docker @c exec -T api-a python -m competition_engine.scoring.reconcile $e
```

Звірка P4 бере **один read-only REPEATABLE READ**. Джерело для повторного обчислення — `submissions`, а не `solves`, `task_scores`, Redis чи рядки знімка. Для кожної правильної пари обирається мінімальна трійка, далі обчислюються перемога, значення, підсумки та місця всіх записів. Перевіряються також посилання Solve та переможця на конкретні спроби, обробка всіх спроб, фінальний статус, публічні імена й порядок рядків. Код виходу 0 тільки за порожньої різниці. Без незалежного списку квитанцій звірка не доводить, що база не втратила прийнятих записів.

## Стик із компонентами колег

У точці складання реального worker/каталогу імпортуйте типи й підставте один екземпляр замість тестових адаптерів. Робочий приклад, який виконується, — `tests/profile/demo.py`.

```python
from competition_engine.contracts.ports import CheckedFactSink, ProgressPort
from competition_engine.contracts.types import CheckedSubmission
from competition_engine.scoring.ledger import ScoreLedger

score_ledger = ScoreLedger()
checked_fact_sink: CheckedFactSink = score_ledger
progress_reader: ProgressPort = score_ledger

# Усередині транзакції worker: наявний submissions-рядок; tx = psycopg.Connection.
def accept_verified(fact: CheckedSubmission, tx):
    applied = checked_fact_sink.apply_checked(fact, tx)
    status = ('correct' if applied.new_solve else 'already_solved') if fact.correct else 'incorrect'
    tx.execute('UPDATE submissions SET status=%s,correct=%s,checked_at=now() WHERE submission_id=%s',
               (status, fact.correct, fact.submission_id))
    return applied  # commit/rollback належить worker; не викликати повторно для вже завершеного статусу

# Після commit, у каталозі: без звернення до знімка або Redis.
def prerequisite_solved(event_id, entry_id, prerequisite_task_id):
    return prerequisite_task_id in progress_reader.get_solved_tasks(event_id, entry_id).solved_tasks
```

Для пакетного worker блокувати завдання в одному порядку (`task_id` в UTF-8). Каталог фіксує `tasks.scoring_config` та `config_version` при публікації. Приймання заповнює довговічний реєстр `ingress_runs` **до допуску**; рестарт не стирає попереднього запуску. `EXPECTED_INGRESS_IDS=A,B` фіксує очікувані вузли. Позначка `drained` разом із `drained_at` означає, що всі вчасні записи цього запуску вже завершили COMMIT і нових більше не буде. Відсутність процесу не є підтвердженням. Для інтеграції у спільному Compose використати реальні міграції catalog/intake перед scoring, ту саму `DATABASE_URL`, `REDIS_URL`, реальний календар події та **не** викликати `--standalone` або `tests.profile.demo`.

Контракт DDL на стику: потрібні `UNIQUE(event_id,task_id)`, `UNIQUE(event_id,entry_id)` і `UNIQUE(event_id,task_id,entry_id,submission_id)` на відповідних таблицях власників. Intake має перевіряти допустимість створення нового `ingress_run` під блокуванням події; після `finished` новий запуск приймання не відкривається. Залік не може сам довести, що незареєстрований вузол не приймав запитів.

Для перевірки реальних стиків використовуйте [інтегрований стенд](docs/integrated.md) та `load/integrated.py`. Режим `--faults worker` перевіряє накопичення та спорожнення черги, `--faults api` — доступність через інший вузол при штатній зупинці процесу. Клієнтські квитанції зберігаються окремо від БД.

Методика та точні команди повтору: [P3](load/README.md). Фактичні результати функціональних перевірок та автономного відновлення: [протокол](evidence/acceptance.md).

Завершений автономний P3: [таблиця та графік](load/results/20261130T195104Z-8b701f/report.md) · [машинозчитувана статистика](load/results/20261130T195104Z-8b701f/summary.json). Для однієї сторінки з 50 рядків спільна підтверджена сходинка становила 175 GET/с; це не результат для всього рушія.

## Три хвилини демонстрації

1. **0:00–1:00.** Покажіть `docker @c logs seed` після чистого старту або запустіть `demo --event` для нової події за командами вище. S2 приходить у залік раніше, але S1 має ранішу серверну мітку: first blood переходить від G2 до G1. S3 правильна, та нового командного Solve немає; S4 хибна.
2. **1:00–2:00.** Відкрийте сторінку рейтингу. Після S5 друга команда без нового подання має 99 замість 100. Дві команди ділять місце 2; сума 318. Покажіть `?page=1&version=5` на JSON-маршруті E1: це окрема незмінна версія, навіть коли F5 уже показує новішу.
3. **2:00–3:00.** Відкрийте збережений `report.md` P3: однаковий набір, фактичні p95 та SQL-транзакції, а не заявлена кількість користувачів. Для завершеної демоподії покажіть вихід `reconcile` з `differences: []` після відновлення. Явно відокремте цей доказ від майбутньої відмови реального worker під потоком квитанцій.
