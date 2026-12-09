"""Повторна побудова звіту: python load/p2_report.py ШЛЯХ/summary.json."""
import html
import json
import statistics
import sys
from pathlib import Path

CHECK_NAMES = {'planned_started': 'план стартів', 'technical_errors_below_1pct': 'тех. помилки',
               'receipt_p95': 'p95 квитанції', 'queue_drained': 'осушення черги',
               'receipts_match_db': 'квитанції = БД', 'retries_consistent': 'повтори',
               'reconciled': 'звірка заліку', 'freshness_p95': 'свіжість'}


def ms(v):
    return '—' if v is None else f'{v:.1f}'


def sec(v):
    return '—' if v is None else f'{v:.2f}'


def cpu(r, svc):
    v = r['resources'].get(svc, {}).get('mean_cpu_percent')
    return '—' if v is None else f'{v:.0f}'


def errs(r):
    return f"{r['network_errors']}/{r['http_5xx']}/{r['other_http_errors']}"


def verdict(r):
    return 'так' if r['passed'] else 'ні (' + ', '.join(CHECK_NAMES[k] for k, ok in r['checks'].items() if not ok) + ')'


def render(data, out):
    env = data['environment']
    windows = data['windows']
    cal = [r for r in windows if r['phase'] == 'calibration']
    main = [r for r in windows if r['phase'] == 'main']
    hardware = f"{env['host']['cpu_model']}; Docker: {env['engine']['NCPU']} vCPU / {env['engine']['MemTotal'] / 2**30:.1f} GiB"
    disk = env['host'].get('storage_note') or 'не задано (--disk); інвентар lsblk — у summary.json'
    t = data['thresholds']
    mix = data['mix']
    budget = data['cpu_budget']
    text = [f"# P2 · {data['run_id']}", '',
            f"**Доказ:** {data['evidence']}, `{data['profile']}`: справжні каталог, приймання, worker, залік і видавець "
            f"на спільних PostgreSQL і Redis. {data['dataset']['participants']} учасників особистого заліку, "
            f"{data['dataset']['tasks_per_event']} завдань at_start; **окрема нова подія на кожне вікно** (однаковий початковий стан).", '',
            f"**Потік:** відкритий `constant-arrival-rate`, тип операції за номером ітерації: {mix['submissions']:.0%} подань, "
            f"{mix['leaderboard']:.0%} читань рейтингу, {mix['catalog']:.0%} каталогу завдань. Серед нових подань ≈{mix['correct_share']:.0%} "
            f"правильних; ≈{mix['retry_share']:.0%} подань — контрольний повтор попереднього Idempotency-Key. "
            f"Потік `hot`: {mix['hot_task_share']:.0%} подань в одне завдання (§12, окремий прогін).", '',
            f"**Порівняння вузлів при явному бюджеті CPU:** `one` — увесь потік на api-a з лімітом {budget:g} CPU; "
            f"`two` — порівну на api-a і api-b по {budget / 2:g} CPU (`docker update --cpus`). Worker, видавець, PostgreSQL і Redis "
            "однакові в обох режимах. Генератор звертається до вузлів напряму, без Nginx.", '',
            f"**Стенд:** {hardware}. Диск: `{disk}`. Ліміти контейнерів, ID образів, Git і відбиток джерел — у `summary.json`. "
            "Генератор працює на тому самому Docker Engine.", '',
            f"**Пороги, задані до виміру:** p95 до квитанції ≤ {t['receipt_p95_ms']:g} мс; технічних помилок <1%; "
            f"жодної пропущеної ітерації; черга осушена ≤ {t['drain_timeout_s']:g} с після вікна; кожна квитанція k6 є в БД "
            f"і навпаки; повтор ключа повертає ту саму квитанцію; незалежна звірка заліку без розбіжностей; "
            f"свіжість рейтингу p95 ≤ {t['freshness_p95_s']} с.", '',
            '![p95 до квитанції, основні повтори](p2.svg)', '']
    if cal:
        text += [f"## Калібрування ({data['calibration_seconds']} с, потік mixed)", '',
                 '| Ціль, оп/с | Вузли | Факт старт/с | Квитанцій/с | Квитанція p50 / p95, мс | Рейтинг / каталог p95, мс | '
                 'Пропущено | Помилки¹ | Черга max / осушення, с | Пройшло |',
                 '|---:|---|---:|---:|---:|---:|---:|---:|---:|---|']
        for r in cal:
            text.append(f"| {r['target_rate']} | {r['topology']} | {r['started_rps']:.1f} | {r['receipts_rps']:.1f} | "
                        f"{ms(r['receipt']['p50_ms'])} / {ms(r['receipt']['p95_ms'])} | "
                        f"{ms(r['leaderboard']['p95_ms'])} / {ms(r['catalog']['p95_ms'])} | {r['dropped_iterations']} | "
                        f"{errs(r)} | {r['queue']['max_pending']} / {sec(r['drain_seconds'])} | {verdict(r)} |")
        text.append('')
    text += [f"## Основне порівняння ({data['main_seconds']} с кожний рядок, {data.get('main_rate')} оп/с)", '',
             '| № | Потік | Вузли | Квитанцій/с | Квитанція p50 / p95, мс | Вердикт p95, с² | Черга max / осушення, с | '
             'Очікують блокування max / сер.³ | Помилки¹ | CPU api-a / api-b / worker / PG, %⁴ | Свіжість p95, с⁵ | Пройшло |',
             '|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|']
    for r in main:
        q = r['queue']
        locks = '—' if q['max_lock_waiters'] is None else f"{q['max_lock_waiters']} / {q['mean_lock_waiters']:.2f}"
        text.append(f"| {r['repeat']} | {r['mix']} | {r['topology']} | {r['receipts_rps']:.1f} | "
                    f"{ms(r['receipt']['p50_ms'])} / {ms(r['receipt']['p95_ms'])} | {sec(r['db_window']['verdict_s']['p95'])} | "
                    f"{q['max_pending']} / {sec(r['drain_seconds'])} | {locks} | {errs(r)} | "
                    f"{cpu(r, 'api-a')} / {cpu(r, 'api-b')} / {cpu(r, 'worker')} / {cpu(r, 'postgres')} | "
                    f"{sec(r['db_window']['freshness_s']['p95'])} | {verdict(r)} |")
    text += ['', '## Підсумок за конфігураціями', '',
             '| Потік | Вузли | Успішних повторів | Медіана p95 квитанції, мс | Медіана читання рейтингу p95, мс | '
             'Медіана осушення, с | Запити A / B |', '|---|---|---:|---:|---:|---:|---:|']
    for mix_name in ('mixed', 'hot'):
        for topology in ('one', 'two'):
            rows = [r for r in main if r['mix'] == mix_name and r['topology'] == topology]
            if not rows:
                continue

            def median(values):
                values = [v for v in values if v is not None]
                return statistics.median(values) if values else None
            nodes = f"{sum(r['nodes']['A'] for r in rows)} / {sum(r['nodes']['B'] for r in rows)}"
            text.append(f"| {mix_name} | {topology} | {sum(r['passed'] for r in rows)}/{len(rows)} | "
                        f"{ms(median(r['receipt']['p95_ms'] for r in rows))} | "
                        f"{ms(median(r['leaderboard']['p95_ms'] for r in rows))} | "
                        f"{sec(median(r['drain_seconds'] for r in rows))} | {nodes} |")
    text += ['', '¹ Мережа / HTTP 5xx / інші неочікувані коди. Хибний прапор (202), контрольний повтор (200) — бізнес-результат, не помилка.',
             '² Від `received_at` до `checked_at` у БД: черга + перевірка + залік в одній транзакції worker-а, усі спроби події.',
             '³ Сеанси PostgreSQL з `wait_event_type = Lock`, вибірка кожні 0,5 с під час вікна (psql у контейнері postgres).',
             '⁴ Середнє дискретних вибірок `docker stats` у вікні, 100% = одне ядро. У режимі `one` api-b простоює.',
             '⁵ Оцінка з часових міток БД: від вердикту нового Solve до першого готового знімка з пізнішим `built_at`. '
             'Точний вимір видимості через HTTP — у P3.', '',
             '## Межа доказу', '',
             'Найвища успішна сходинка скінченної сітки — нижня підтверджена межа, а не стеля; короткі калібрувальні вікна '
             'не підтверджують місткість. Висновок не переноситься на інший диск, хост або більший набір даних. '
             'Інваріанти (немає подвійного заліку, втрачених квитанцій, двох first blood) перевіряє незалежна звірка '
             '`scoring.reconcile` після фіналізації кожної події вікна. Відмову вузла чи worker-а P2 не перевіряє — це P4.', '',
             'Сирі метрики k6 — `*.log` (рядок `P2_SUMMARY=`), вибірки Docker — `resources.jsonl`, усе інше — `summary.json`.']
    (out / 'report.md').write_text('\n'.join(text) + '\n', encoding='utf-8')

    values = [r['receipt']['p95_ms'] or 0 for r in main]
    maximum = max([1, *values, data['thresholds']['receipt_p95_ms']])
    height = 70 + 24 * len(main)
    limit_x = 190 + 440 * data['thresholds']['receipt_p95_ms'] / maximum
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="720" height="{height}" viewBox="0 0 720 {height}">',
           '<rect width="100%" height="100%" fill="white"/><g font-family="sans-serif" font-size="13" fill="#17212d">',
           f'<text x="10" y="20">p95 до квитанції, мс · {data.get("main_rate")} оп/с · бюджет {budget:g} CPU</text>',
           f'<line x1="{limit_x:.1f}" y1="30" x2="{limit_x:.1f}" y2="{height - 30}" stroke="#888" stroke-dasharray="4 3"/>',
           f'<text x="{limit_x + 4:.1f}" y="40" font-size="11" fill="#555">SLO {data["thresholds"]["receipt_p95_ms"]:g}</text>']
    for i, r in enumerate(main):
        y = 46 + i * 24
        w = 440 * (r['receipt']['p95_ms'] or 0) / maximum
        color = '#3479ac' if r['topology'] == 'one' else '#b44839'
        svg.append(f'<text x="10" y="{y + 12}">{r["repeat"]} · {r["mix"]} · {r["topology"]}</text>'
                   f'<rect x="190" y="{y}" width="{w:.1f}" height="15" fill="{color}"/>'
                   f'<text x="{196 + w:.1f}" y="{y + 12}">{ms(r["receipt"]["p95_ms"])}</text>')
    svg += [f'<text x="10" y="{height - 10}" font-size="11">{html.escape(hardware)}</text>', '</g></svg>']
    (out / 'p2.svg').write_text('\n'.join(svg) + '\n', encoding='utf-8')


if __name__ == '__main__':
    p = Path(sys.argv[1])
    render(json.loads(p.read_text(encoding='utf-8')), p.parent)
