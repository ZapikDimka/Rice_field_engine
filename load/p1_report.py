"""Повторна побудова звіту P1: python load/p1_report.py ШЛЯХ/summary.json."""
import html
import json
import sys
from pathlib import Path


def _yes(ok):
    return 'так' if ok else 'ні'


def _errs(r):
    return f"{r['network_errors']}/{r['http_5xx']}/{r['other_http_errors']}/{r['size_mismatch']}"


def _cpu(r, svc):
    value = r['resources'].get(svc, {}).get('mean_cpu_percent')
    return '—' if value is None else f'{value:.0f}'


def render(data, out):
    env = data['environment']
    ds = data['dataset']
    w = data['windows']
    th = data['thresholds']
    hardware = f"{env['host']['cpu_model']}; Docker: {env['engine']['NCPU']} vCPU / {env['engine']['MemTotal']/2**30:.1f} GiB"
    disk = env['host'].get('storage_note') or env['host'].get('disks') or 'не визначено; задайте --disk'
    text = [f"# P1 · {data['run_id']}", '',
            f"**Доказ:** {data['evidence']}, профіль `{data['profile']}`, подія `{data['event']}`; "
            f"{ds['participants']} учасників з окремими сесіями, по одному «популярному» і {ds['distinct_files']} різних "
            f"файлів 1 МБ та 25 МБ (seed байтів `{ds['dataset_seed']}`). Перед навантаженням кожен об’єкт завантажено і "
            f"звірено з розміром і SHA-256 у БД: {_yes(data['integrity']['all_match'])} ({data['integrity']['objects']} об’єктів).", '',
            f"**Стенд:** {hardware}. Диск: `{disk}`. Ліміти контейнерів, ID образів, Git і відбиток джерел — у `summary.json`. "
            f"Генератор k6 — контейнер у тій самій мережі Compose на тому самому Docker Engine; API має `cpus: 1`.", '',
            f"**Заздалегідь задані цілі:** видача посилання p95 ≤ {th['link_p95_ms']:.0f} мс; до першого байта p95 ≤ "
            f"{th['ttfb_p95_ms']:.0f} мс; технічних помилок <1%; пропущених ітерацій 0; неповних передач 0. "
            "Це локальні орієнтири стенда, не SLO квитанції.", '',
            f"**Контрольні прапори:** {data['control_flags']}.", '', '![P1](p1.svg)', '',
            '## 1. Синхронний сплеск запитів на доступ', '',
            'Кожен учасник один раз одночасно запитує `POST /tasks/{t}/attachments/{a}/link` зі своєю сесією та CSRF: '
            'перевірка сесії, членства, відкриття завдання й підпис URL. Байти не передаються.', '',
            '| № | Файл | Запитів | Розкид стартів, с | Тривалість сплеску, с | p50 / p95 / max, мс | Помилки¹ | Пройшло |',
            '|---:|---|---:|---:|---:|---:|---:|---|']
    for r in (r for r in w if r['phase'] == 'burst'):
        text.append(f"| {r['repeat']} | {r['target']} | {r['successes']}/{r['planned']} | {r['start_spread_seconds']:.2f} | "
                    f"{r['wall_seconds']:.2f} | {r['p50_ms']:.1f} / {r['p95_ms']:.1f} / {r['max_ms']:.1f} | {_errs(r)} | {_yes(r['passed'])} |")

    def rate_tables(kind, size, title, metric):
        rows = [r for r in w if r['kind'] == kind and r['size'] == size and r['phase'] in ('calibration', 'main')]
        out_rows = [f'## {title}', '',
                    f'| Фаза | № | Файл | Ціль старт/с | Факт старт/с | Успішно/с | {metric} | Помилки¹ | Пропущено | '
                    + ('МБ/с | ' if kind == 'download' else '') + 'CPU API / сховище / PG, % | Пройшло |',
                    '|---|---:|---|---:|---:|---:|---:|---:|---:|' + ('---:|' if kind == 'download' else '') + '---:|---|']
        for r in rows:
            m = (f"{r['p50_ms']:.1f} / {r['p95_ms']:.1f}" if kind == 'link'
                 else f"{r['ttfb_p50_ms']:.1f} / {r['ttfb_p95_ms']:.1f} · {r['p95_ms']:.0f}")
            out_rows.append(f"| {'калібр.' if r['phase'] == 'calibration' else 'основна'} | {r['repeat'] or '—'} | {r['target']} | "
                            f"{r['target_rate']} | {r['started_rps']:.1f} | {r['achieved_rps']:.1f} | {m} | {_errs(r)} | "
                            f"{r['dropped_iterations']} | " + (f"{r['mb_per_s']:.1f} | " if kind == 'download' else '')
                            + f"{_cpu(r, 'api-a')} / {_cpu(r, 'files')} / {_cpu(r, 'postgres')} | {_yes(r['passed'])} |")
        return out_rows + ['']

    text += [''] + rate_tables('link', None, '2. Сталий потік видачі посилань (калібрування 5 с, основні вікна '
                                              f"{data['main_seconds']} с)", 'p50 / p95, мс')
    for size, label in (('1mb', '1 МБ'), ('25mb', '25 МБ')):
        text += rate_tables('download', size, f'3. Передачі {label} напряму зі сховища',
                            'TTFB p50 / p95 · повна p95, мс')
    text += ['¹ Мережа / HTTP 5xx / інші не-200 / неповний розмір. Бізнес-відмов у плані немає: усі учасники мають право на файл.', '',
             '«Факт старт/с» — розпочаті ітерації за тривалість вікна; «Успішно/с» — HTTP 200 повного розміру за тривалість вікна. '
             'TTFB — `http_req_waiting` k6 (від надсилання запиту до першого байта відповіді); повна — `http_req_duration`. '
             'МБ/с — корисні байти (10⁶) за час від першого старту до останнього завершення у вікні. '
             'Підписані URL для генератора видає справжній `AttachmentService.issue_link` перед кожним вікном, з адресою сховища '
             'всередині мережі (`files:9000`); браузер отримує ту саму перевірку з публічною адресою.', '',
             '## Межа доказу', '']
    main_rate = data.get('main_rate', {})
    for kind, size, name in (('link', None, 'видача посилань'), ('download', '1mb', 'передачі 1 МБ'),
                             ('download', '25mb', 'передачі 25 МБ')):
        rows = [r for r in w if r['phase'] == 'main' and r['kind'] == kind and r['size'] == size]
        n = sum(r['passed'] for r in rows)
        rate = main_rate.get(size or 'link')
        mbps = [r['mb_per_s'] for r in rows] if kind == 'download' else []
        text.append(f"* **{name}:** {n}/{len(rows)} основних вікон пройшли при {rate} старт/с"
                    + (f" (корисний потік {min(mbps):.1f}–{max(mbps):.1f} МБ/с)" if mbps else '') + '; '
                    + ('сходинку підтверджено для популярного й різних файлів.' if rows and n == len(rows)
                       else 'сходинку не підтверджено повністю.'))
    bursts = [r for r in w if r['phase'] == 'burst']
    text.append(f"* **сплеск:** {sum(r['passed'] for r in bursts)}/{len(bursts)} сплесків по {ds['participants']} запитів пройшли.")
    text += ['', 'Сходинки калібрування — 5 с і зупиняються на першій невдалій; найвища підтверджена сходинка є нижньою межею, '
             'а не фізичною стелею. Сходинки передач обмежені сіткою драйвера: при 25 МБ навіть максимальна ціль — це '
             'вже сотні МБ/с у межах одного Docker Engine, без мережі між машинами. Висновок не переноситься на інший хост, '
             'диск чи мережу, і не є прогнозом для 100 000 учасників (2,5 ТБ стартового трафіку, ТЗ NFR-01) — він показує, '
             'як поводиться саме цей стенд; байти файлів не проходять через процес API.', '',
             'Сирий вихід k6 разом із метриками вікна (рядок `P1_SUMMARY=`) — `*.log`, вибірки Docker — `resources.jsonl`, '
             'усі рядки й пороги — `summary.json`.']
    (out / 'report.md').write_text('\n'.join(text) + '\n', encoding='utf-8')

    main = [r for r in w if r['phase'] == 'main']
    groups = [('link', None, 'p95 посилання, мс', 'p95_ms'), ('download', '1mb', 'TTFB p95 1 МБ, мс', 'ttfb_p95_ms'),
              ('download', '25mb', 'TTFB p95 25 МБ, мс', 'ttfb_p95_ms')]
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="760" height="{h}" viewBox="0 0 760 {h}">',
           '<rect width="100%" height="100%" fill="white"/><g font-family="sans-serif" font-size="13" fill="#17212d">',
           f'<text x="10" y="20">P1 · основні вікна · {html.escape(data["evidence"])}</text>']
    y = 36
    for kind, size, title, key in groups:
        rows = [r for r in main if r['kind'] == kind and r['size'] == size]
        if not rows:
            continue
        top = max(1, *(r[key] for r in rows))
        svg.append(f'<text x="10" y="{y + 12}" font-weight="bold">{title} · {data["main_rate"].get(size or "link")} старт/с</text>')
        y += 18
        for r in rows:
            width = 420 * r[key] / top
            color = '#3479ac' if r['target'] == 'popular' else '#b44839'
            svg.append(f'<text x="22" y="{y + 12}">{r["repeat"]} · {r["target"]}</text>'
                       f'<rect x="150" y="{y}" width="{width:.1f}" height="14" fill="{color}"/>'
                       f'<text x="{156 + width:.1f}" y="{y + 12}">{r[key]:.1f}</text>')
            y += 19
        y += 8
    svg += [f'<text x="10" y="{y + 12}" font-size="11">{html.escape(hardware)}</text>', '</g></svg>']
    (out / 'p1.svg').write_text('\n'.join(svg).replace('{h}', str(y + 24)) + '\n', encoding='utf-8')


if __name__ == '__main__':
    p = Path(sys.argv[1])
    render(json.loads(p.read_text(encoding='utf-8')), p.parent)
