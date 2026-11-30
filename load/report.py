"""Повторна побудова звіту: python load/report.py ШЛЯХ/summary.json."""
import html
import json
import math
import statistics
import sys
from pathlib import Path


def render(data, out):
    env = data['environment']
    windows = data['windows']
    cal = [r for r in windows if r['phase']=='calibration']
    main = [r for r in windows if r['phase']=='main']
    fresh = data['freshness']['samples']
    lag = sorted(max(v['seconds'] for v in item['visible'].values()) for item in fresh)
    lag95 = lag[math.ceil(.95*len(lag))-1]
    build = [v['build_publish_seconds'] for v in data['builds']]
    hardware = f"{env['host']['cpu_model']}; Docker: {env['engine']['NCPU']} vCPU / {env['engine']['MemTotal']/2**30:.1f} GiB"
    disk = env['host'].get('storage_note') or env['host'].get('disks') or 'Не визначено; задайте --disk'
    s = data['snapshot']
    text = [f"# P3 · {data['run_id']}", '', f"**Доказ:** {data['evidence']}, `{data['profile']}`; `{data['event']}`, "
            f"seed `{data['dataset']['seed']}`, версія **{s['version']}**, {s['rows']} рядків / {s['pages']} стор. по {s['page_size']}. "
            f"Звірено всі поля до навантаження: SHA-256 `{s['content_sha256']}`.", '',
            f"**Стенд:** {hardware}. Тип диска/інвентар: `{disk}`. Ліміти кожного контейнера, інтерфейс мережі, ID образів, "
            f"Git, стан змін та відбиток джерел — у `summary.json`. Генератор на тому самому Docker Engine.", '',
            f"**Заздалегідь задана ціль P3:** p95 GET ≤ {data['thresholds']['read_p95_ms']} мс, "
            "технічних помилок <1%, жодної пропущеної ітерації. 500 мс у ТЗ — до квитанції, не до сторінки.", '',
            '![p95 читання за режимом і повтором](p3.svg)', '', '## Калібрування (5 с на шлях)', '',
            '| Ціль, RPS | Шлях | HTTP 200/с | p50 / p95, мс | Пропущено | Помилки¹ | Критерії читання |',
            '|---:|---|---:|---:|---:|---:|---|']
    def errs(r):
        return f"{r['network_errors']}/{r['http_5xx']}/{r['other_http_errors']}"
    def yes(ok):
        return 'так' if ok else 'ні'
    for r in cal:
        text.append(f"| {r['target_rate']} | {r['mode']} | {r['achieved_rps']:.2f} | {r['p50_ms']:.2f} / {r['p95_ms']:.2f} | "
                    f"{r['dropped_iterations']} | {errs(r)} | {yes(r['passed_read'])} |")
    text += ['', '## Основне порівняння (60 с кожний рядок)', '',
             '| № | Шлях | Ціль / факт HTTP 200/с | p50 / p95, мс | Пропущено | Помилки¹ | SQL tx/с² | CPU PG / k6, % | Redis hit / PG read³ | Пройшло |',
             '|---:|---|---:|---:|---:|---:|---:|---:|---:|---|']
    for r in main:
        cpu = r['resources']
        m = r['api_counter_delta'][r['mode']]
        text.append(f"| {r['repeat']} | {r['mode']} | {r['target_rate']} / {r['achieved_rps']:.2f} | {r['p50_ms']:.2f} / {r['p95_ms']:.2f} | "
                    f"{r['dropped_iterations']} | {errs(r)} | {r['db_tx_s']:.2f} | "
                    f"{cpu['postgres']['mean_cpu_percent']:.1f} / {cpu['k6']['mean_cpu_percent']:.1f} | "
                    f"{m['competition_snapshot_cache_hits_total']} / {m['competition_snapshot_cache_misses_total']} | {yes(r['passed_read'])} |")
    text += ['', '¹ Мережа / HTTP 5xx / інші не-200. Усі окремо, без бізнес-відмов чи повторних запитів.',
             '² Δ(commit + rollback) / час між знімками pg_stat_database, включно з фоновим видавцем та спостерігачем. Це не число SQL-запитів.',
             '³ Лічильники конкретного API за вікно, без прогріву. У postgres-режимі misses означає читання з БД.', '',
             '## Публікація й свіжість', '',
             f"Три окремі побудови нової версії (узгоджена БД → COMMIT → копія Redis): "
             f"{', '.join(f'{v*1000:.1f}' for v in build)} мс (медіана {statistics.median(build)*1000:.1f} мс). "
             f"Окремий потік 10 GET/с: {len(lag)} підтверджених змін, p95 до видимості у **двох** latest ≤ {lag95:.3f} с "
             f"(емпіричний nearest-rank, включно з опитуванням). Ціль ≤5 с: {yes(lag95<=5)}. "
             'Це не вік старої сторінки та не час виконання одного SELECT.', '', '## Межа доказу', '']
    for mode in ('postgres','redis'):
        rows = [r for r in main if r['mode']==mode]
        n = sum(r['passed_read'] for r in rows)
        text.append(f"* **{mode}:** {n}/{len(rows)} успішних повторів при {data['main_rate']} GET/с; " +
                    ('це підтверджена 60-секундна сходинка читання.' if n==3 else 'ця 60-секундна сходинка читання не підтверджена тричі.'))
    text += ['', 'Короткі калібрувальні сходинки не є підтвердженою місткістю; вище перевіреної інтенсивності, на іншому диску або на іншому хості висновок не переноситься. '
             'У P3 немає приймання прапорів, квитанцій чи осушення черги: загальну місткість P2/P4, гарантії відновлення та міжнародний масштаб ці дані не доводять.', '',
             'Сирі метрики k6 — файли `*.log`, сирі вибірки Docker — `resources.jsonl`, усі різниці SQL/HTTP, ресурси й пороги — `summary.json`.']
    (out/'report.md').write_text('\n'.join(text)+'\n', encoding='utf-8')
    maximum = max(1, *(r['p95_ms'] for r in main))
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="700" height="250" viewBox="0 0 700 250">',
           '<rect width="100%" height="100%" fill="white"/><g font-family="sans-serif" font-size="14" fill="#17212d">',
           f'<text x="10" y="22">p95 HTTP, мс · {data["main_rate"]} GET/с · {html.escape(data["evidence"])}</text>']
    for i, r in enumerate(main):
        y = 40+i*27
        w = 435*r['p95_ms']/maximum
        color = '#3479ac' if r['mode']=='postgres' else '#b44839'
        svg.append(f'<text x="12" y="{y+13}">{r["repeat"]} · {r["mode"]}</text><rect x="140" y="{y}" width="{w:.1f}" height="16" fill="{color}"/><text x="{148+w:.1f}" y="{y+13}">{r["p95_ms"]:.2f}</text>')
    svg += [f'<text x="12" y="235" font-size="12">{html.escape(hardware)}</text>', '</g></svg>']
    (out/'p3.svg').write_text('\n'.join(svg)+'\n', encoding='utf-8')


if __name__ == '__main__':
    p = Path(sys.argv[1])
    render(json.loads(p.read_text(encoding='utf-8')), p.parent)
