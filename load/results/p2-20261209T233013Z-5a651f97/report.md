# P2: фініш на одному та двох API

Серія `p2-20261209T233013Z-5a651f97`: **12 / 12** повних незалежних вимірів; усі критерії пройдено у **12 / 12**. Неповний вимір не є виміряною межею; перевищення SLO за наявних сирих даних не вилучає вікно.

Ціль 40 основних оп./с × 60 с; 80 облікових записів, seed 17. API отримують рівно 2 CPU сумарно; по одному процесу uvicorn на репліку. Другий API додає другий процес і незалежний набір пулів каталогу, приймання та заліку з тим самим DB_POOL_SIZE=6 для кожної репліки (не обмеження на ВСІ з’єднання). Це порівняння розгортань, а не ізольований експеримент зі зміною лише планування CPU. Генератор k6 — інший контейнер тієї самої локальної Docker-мережі, спільний хост.

[Метод та критерії](../../P2.md) · [машиночитаний підсумок](comparison.json)

Версія `daf17fcd2000c95663d1b58003dc39127dfec2dc`, SHA-256 джерел `dd35fa8916f0d4bb14585a38794663c80dab842f0354981297ef2228cad3d5c8`; AMD Ryzen 7 6800H with Radeon Graphics         , RAM хоста 15.2 GiB; Docker: 16 логічних CPU, 7.8 GiB, драйвер overlay2. Фізичний диск, RAM і ліміти кожного контейнера — [у першій інвентаризації](01-spread-pair1-1api/summary.json).

![p95 кожного вікна](receipt-p95.svg)

|Вікно (сирі дані)|Mix старт/с|POST / рейтинг / каталог|HTTP поза міксом|p50 / p95 квит., мс|Техн., %|Мережа / 5xx / dropped|ACK відповіді / унікальні|Ingress A / B|Вимір / SLO¹ / звірка|
|---|---:|---|---:|---|---:|---|---|---|---|
|[01-spread-pair1-1api](01-spread-pair1-1api/summary.json)|40.00|1440 / 720 / 240|26|18.0 / 27.0|0.000|0 / 0 / 0|1448 / 1208|2400 / 0|так / так / так|
|[02-spread-pair1-2api](02-spread-pair1-2api/summary.json)|40.00|1440 / 720 / 240|24|18.0 / 29.0|0.000|0 / 0 / 0|1448 / 1208|1204 / 1196|так / так / так|
|[03-spread-pair2-2api](03-spread-pair2-2api/summary.json)|40.00|1440 / 720 / 240|26|19.0 / 34.0|0.000|0 / 0 / 0|1448 / 1208|1199 / 1201|так / так / так|
|[04-spread-pair2-1api](04-spread-pair2-1api/summary.json)|40.00|1440 / 720 / 240|21|19.0 / 26.0|0.000|0 / 0 / 0|1448 / 1208|2400 / 0|так / так / так|
|[05-spread-pair3-1api](05-spread-pair3-1api/summary.json)|40.00|1440 / 720 / 240|31|24.0 / 136.1|0.000|0 / 0 / 0|1448 / 1208|2400 / 0|так / так / так|
|[06-spread-pair3-2api](06-spread-pair3-2api/summary.json)|40.00|1440 / 720 / 240|24|19.0 / 36.0|0.000|0 / 0 / 0|1448 / 1208|1200 / 1200|так / так / так|
|[07-hot-pair1-2api](07-hot-pair1-2api/summary.json)|40.00|1440 / 720 / 240|24|19.0 / 47.0|0.000|0 / 0 / 0|1448 / 1208|1201 / 1199|так / так / так|
|[08-hot-pair1-1api](08-hot-pair1-1api/summary.json)|40.00|1440 / 720 / 240|22|18.0 / 25.0|0.000|0 / 0 / 0|1448 / 1208|2400 / 0|так / так / так|
|[09-hot-pair2-1api](09-hot-pair2-1api/summary.json)|40.00|1440 / 720 / 240|27|18.0 / 23.0|0.000|0 / 0 / 0|1448 / 1208|2400 / 0|так / так / так|
|[10-hot-pair2-2api](10-hot-pair2-2api/summary.json)|40.00|1440 / 720 / 240|20|19.0 / 30.0|0.000|0 / 0 / 0|1448 / 1208|1202 / 1198|так / так / так|
|[11-hot-pair3-2api](11-hot-pair3-2api/summary.json)|40.00|1440 / 720 / 240|25|20.0 / 34.0|0.000|0 / 0 / 0|1448 / 1208|1202 / 1198|так / так / так|
|[12-hot-pair3-1api](12-hot-pair3-1api/summary.json)|40.00|1440 / 720 / 240|20|18.0 / 24.0|0.000|0 / 0 / 0|1448 / 1208|2400 / 0|так / так / так|

¹ SLO у цій колонці: p95 квитанції ≤500 мс та технічних відмов <1%. Пропуски, пороги k6, надійність, семантика та звірка — окремі перевірки, не тотожні SLO.

|Вікно|Pending пік / в кінці аудиту|Доробка після вікна, с|Lock-зрізи з очікуванням / усі (пік сесій)|Δ deadlocks|CPU середній %, A / B / PG / worker / k6|Кожний первинний артефакт|
|---|---|---:|---|---:|---|---|
|01-spread-pair1-1api|4 / 0|0.000|0 / 60 (0)|0|49.8 / — / 21.8 / 17.3 / 6.9|[Docker](01-spread-pair1-1api/resources.jsonl), [БД](01-spread-pair1-1api/queue.jsonl), [k6](01-spread-pair1-1api/k6-summary.json), [ряд метрик](01-spread-pair1-1api/k6-timeseries.json.gz), [ACK](01-spread-pair1-1api/receipts.json)|
|02-spread-pair1-2api|3 / 0|0.000|0 / 60 (0)|0|29.7 / 29.4 / 21.1 / 17.2 / 6.6|[Docker](02-spread-pair1-2api/resources.jsonl), [БД](02-spread-pair1-2api/queue.jsonl), [k6](02-spread-pair1-2api/k6-summary.json), [ряд метрик](02-spread-pair1-2api/k6-timeseries.json.gz), [ACK](02-spread-pair1-2api/receipts.json)|
|03-spread-pair2-2api|3 / 0|0.000|0 / 60 (0)|0|31.5 / 31.1 / 21.1 / 17.4 / 6.9|[Docker](03-spread-pair2-2api/resources.jsonl), [БД](03-spread-pair2-2api/queue.jsonl), [k6](03-spread-pair2-2api/k6-summary.json), [ряд метрик](03-spread-pair2-2api/k6-timeseries.json.gz), [ACK](03-spread-pair2-2api/receipts.json)|
|04-spread-pair2-1api|3 / 0|0.000|0 / 60 (0)|0|50.2 / — / 23.4 / 18.7 / 7.1|[Docker](04-spread-pair2-1api/resources.jsonl), [БД](04-spread-pair2-1api/queue.jsonl), [k6](04-spread-pair2-1api/k6-summary.json), [ряд метрик](04-spread-pair2-1api/k6-timeseries.json.gz), [ACK](04-spread-pair2-1api/receipts.json)|
|05-spread-pair3-1api|5 / 0|0.000|0 / 60 (0)|0|49.0 / — / 21.3 / 16.8 / 6.7|[Docker](05-spread-pair3-1api/resources.jsonl), [БД](05-spread-pair3-1api/queue.jsonl), [k6](05-spread-pair3-1api/k6-summary.json), [ряд метрик](05-spread-pair3-1api/k6-timeseries.json.gz), [ACK](05-spread-pair3-1api/receipts.json)|
|06-spread-pair3-2api|3 / 0|0.000|0 / 59 (0)|0|31.3 / 30.9 / 23.3 / 18.4 / 7.0|[Docker](06-spread-pair3-2api/resources.jsonl), [БД](06-spread-pair3-2api/queue.jsonl), [k6](06-spread-pair3-2api/k6-summary.json), [ряд метрик](06-spread-pair3-2api/k6-timeseries.json.gz), [ACK](06-spread-pair3-2api/receipts.json)|
|07-hot-pair1-2api|3 / 0|0.000|0 / 59 (0)|0|30.9 / 30.9 / 21.7 / 17.7 / 7.0|[Docker](07-hot-pair1-2api/resources.jsonl), [БД](07-hot-pair1-2api/queue.jsonl), [k6](07-hot-pair1-2api/k6-summary.json), [ряд метрик](07-hot-pair1-2api/k6-timeseries.json.gz), [ACK](07-hot-pair1-2api/receipts.json)|
|08-hot-pair1-1api|3 / 0|0.000|0 / 60 (0)|0|48.3 / — / 20.5 / 17.6 / 6.8|[Docker](08-hot-pair1-1api/resources.jsonl), [БД](08-hot-pair1-1api/queue.jsonl), [k6](08-hot-pair1-1api/k6-summary.json), [ряд метрик](08-hot-pair1-1api/k6-timeseries.json.gz), [ACK](08-hot-pair1-1api/receipts.json)|
|09-hot-pair2-1api|3 / 0|0.000|0 / 60 (0)|0|47.7 / — / 20.2 / 17.3 / 6.9|[Docker](09-hot-pair2-1api/resources.jsonl), [БД](09-hot-pair2-1api/queue.jsonl), [k6](09-hot-pair2-1api/k6-summary.json), [ряд метрик](09-hot-pair2-1api/k6-timeseries.json.gz), [ACK](09-hot-pair2-1api/receipts.json)|
|10-hot-pair2-2api|3 / 0|0.000|0 / 59 (0)|0|31.7 / 31.7 / 21.3 / 17.8 / 6.9|[Docker](10-hot-pair2-2api/resources.jsonl), [БД](10-hot-pair2-2api/queue.jsonl), [k6](10-hot-pair2-2api/k6-summary.json), [ряд метрик](10-hot-pair2-2api/k6-timeseries.json.gz), [ACK](10-hot-pair2-2api/receipts.json)|
|11-hot-pair3-2api|3 / 0|0.000|0 / 60 (0)|0|31.6 / 31.1 / 22.0 / 17.5 / 7.1|[Docker](11-hot-pair3-2api/resources.jsonl), [БД](11-hot-pair3-2api/queue.jsonl), [k6](11-hot-pair3-2api/k6-summary.json), [ряд метрик](11-hot-pair3-2api/k6-timeseries.json.gz), [ACK](11-hot-pair3-2api/receipts.json)|
|12-hot-pair3-1api|3 / 0|0.000|0 / 60 (0)|0|47.8 / — / 20.4 / 17.1 / 6.7|[Docker](12-hot-pair3-1api/resources.jsonl), [БД](12-hot-pair3-1api/queue.jsonl), [k6](12-hot-pair3-1api/k6-summary.json), [ряд метрик](12-hot-pair3-1api/k6-timeseries.json.gz), [ACK](12-hot-pair3-1api/receipts.json)|

## Порівняння

|Розподіл|API|Повних / усі критерії|Медіана p95 (розкид min–max), мс|Медіана CPU API сумарно, %²|Pending пік|Зрізи з lock wait|
|---|---:|---|---|---:|---:|---|
|рівномірно|1|3 / 3|27.0 (26.0–136.1)|49.8|5|0/180|
|рівномірно|2|3 / 3|34.0 (29.0–36.0)|62.2|3|0/179|
|гаряче завдання|1|3 / 3|24.0 (23.0–25.0)|47.8|3|0/180|
|гаряче завдання|2|3 / 3|34.0 (30.0–47.0)|62.7|3|0/178|

² 100% Docker CPU ≈ одне повністю зайняте логічне ядро, API-бюджет = 200%. Медіана p95 обчислена з p95 окремих вікон; це не перцентиль об’єднаних запитів.

- Рівномірно: парні різниці p95 (два API мінус один, мс): +2.0, +8.0, -100.1; медіана +2.0 мс. Розподіли подань за завданнями в парах однакові.
- Гаряче завдання: парні різниці p95 (два API мінус один, мс): +22.0, +7.0, +10.0; медіана +10.0 мс. Розподіли подань за завданнями в парах однакові.

**Про вузьке місце.** Найбільша спостережена черга у вимірюваних вікнах — 5; зрізів із сесіями в очікуванні Lock — 0, приріст deadlocks — 0. Зрізи раз на ≈1 с не виявляють усі короткі очікування. Одна фіксована інтенсивність порівнює час відповіді, але не встановлює причину насичення або максимальну пропускну здатність. Порівнюйте чергу, CPU PostgreSQL, worker і генератора вище, а не лише p95.
