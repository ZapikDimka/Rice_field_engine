"""Людинозчитуваний звіт одного змішаного прогону; джерело чисел — summary.json."""
import json
from pathlib import Path


def queue_chart(directory, faults):
    rows = [json.loads(line) for line in (directory/'queue.jsonl').read_text().splitlines()]
    start, end = rows[0]['time'], rows[-1]['time']
    peak = max(1, *(r['pending'] for r in rows))
    def x(t):
        return 45 + 570 * (t-start) / max(1, end-start)
    points = ' '.join(f'{x(r["time"]):.1f},{145-95*r["pending"]/peak:.1f}' for r in rows)
    bars = []
    for i,(name,f) in enumerate(faults.items()):
        left, right = x(f['stopped']), x(f['restarted'])
        bars.append(f'<rect x="{left:.1f}" y="42" width="{right-left:.1f}" height="103" fill="gray" opacity=".16"/>'
                    f'<text x="{left:.1f}" y="{17+i*15}">{name} ↓</text>')
    (directory/'queue.svg').write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="660" height="180" viewBox="0 0 660 180">'
        '<g font-family="sans-serif" font-size="12" fill="darkslategray">'
        + ''.join(bars) + f'<text x="3" y="50">{peak}</text><text x="20" y="146">0</text>'
        '<path d="M44 42V146H615" fill="none" stroke="gray"/>'
        + f'<polyline points="{points}" fill="none" stroke="steelblue" stroke-width="2"/>'
        + f'<text x="45" y="168">Черга pending · 0 с</text><text x="583" y="168">{end-start:.0f} с</text></g></svg>',
        encoding='utf-8')


def memory_mib(raw):
    import re
    match = re.fullmatch(r'([0-9.]+)(B|[KMGT]iB)',raw.split('/')[0].strip())
    if not match:
        return None
    return float(match[1]) * 1024 ** (('B','KiB','MiB','GiB','TiB').index(match[2])-2)


def render(run: dict, directory: Path) -> None:
    lines = [f'# Спільний тест · {run["run_id"]}', '',
             f'**Результат:** {"пройдено" if run["passed"] else "не пройдено"}. '
             f'Профіль `integrated`, {run["participants"]} учасників, '
             f'{run["burst_users"]} учасників у файловому сплеску, '
             f'{run["rate"]} змішаних операцій/с протягом {run["seconds"]} с; зупинки: `{run["fault_mode"]}`.']
    if run.get('faults') and 'recovery_grace_s' in run:
        lines += ['', f'План зупинки: {run["fault_hold_s"]} с. Запас після команди повернення: '
                  f'{run["recovery_grace_s"]} с. Фактичний час для кожного сервісу наведено нижче.']
    if run.get('error'):
        lines += ['', 'Неповний прогін: ' + run['error']]
    metrics = run.get('k6_metrics', {})
    if metrics:
        def val(name, stat):
            return metrics.get(name, {}).get(stat)

        lines += ['', '| Операція | План, % | Фактичні старти | Стартів/с |', '|---|---:|---:|---:|']
        for name, pct, metric in [('Подання',60,'mix_submit'), ('Рейтинг',30,'mix_board'), ('Каталог',10,'mix_catalog')]:
            n = val(metric,'count')
            if n is not None:
                lines.append(f'| {name} | {pct} | {int(n)} | {n/run["seconds"]:.2f} |')
        lines += ['', '| Затримка, мс | p50 | p95 |', '|---|---:|---:|']
        for name, metric in [('Квитанція, весь потік','receipt_ms'),('Квитанція до першої зупинки','baseline_receipt_ms'),
                             ('Поява нового Solve в публічному рейтингу','freshness_ms'),
                             ('Поява Solve до першої зупинки','baseline_freshness_ms'),
                             ('Файли, перший байт','download_ttfb_ms'),('Файли, весь GET','download_duration_ms')]:
            p50, p95 = val(metric,'med'), val(metric,'p(95)')
            if p50 is not None and p95 is not None:
                lines.append(f'| {name} | {p50:.1f} | {p95:.1f} |')
        lines += ['', f'Квитанцій у клієнтському журналі: {run["ack_responses"]} відповідей, '
                  f'{run["unique_acks"]} різних ID. Невиконаних ітерацій: '
                  f'{int(val("dropped_iterations","count") or 0)}. '
                  f'HTTP-запитів k6 (з допоміжними запитами): {int(val("http_reqs","count") or 0)}.']
        for label, metric in [('Технічні відмови змішаного потоку','tech_failures'),
                              ('Технічні відмови до першої зупинки','baseline_tech_failures')]:
            value=val(metric,'rate')
            if value is not None:
                lines.append(f'{label}: {100*value:.3f}%.')
        lines.append(f'Отримано {int(val("download_bytes","count") or 0):,} байтів файлів; '
                     f'відповідей від вузлів A/B: {int(val("api_a","count") or 0)} / {int(val("api_b","count") or 0)}.')
    if 'queue' in run:
        q = run['queue']; stats = run['resources']
        queue_chart(directory, run['faults'])
        peaks = {}
        for line in (directory/'resources.jsonl').read_text().splitlines():
            row=json.loads(line)
            if run['workload_start'] <= row['time'] <= run['workload_end']:
                value=memory_mib(row['memory'])
                if value is not None:
                    peaks[row['service']]=max(value,peaks.get(row['service'],0))
        lines += ['', f'**Черга:** максимум {q["max_pending"]} pending, найбільший вік {q["max_age_s"]:.2f} с; '
                  f'наприкінці {q["last"]["pending"]} pending, {q["last"]["processing_error"]} processing_error.',
                  '', '![Черга та вікна відмов під час тесту](queue.svg)', '',
                  '| Процес | Середній CPU, % | Макс. CPU, % | Пік RAM, MiB | Вибірок |','|---|---:|---:|---:|---:|']
        for name, data in stats.items():
            if data['samples']:
                mem = f'{peaks[name]:.1f}' if name in peaks else '—'
                lines.append(f'| {name} | {data["mean_cpu_percent"]:.1f} | {data["max_cpu_percent"]:.1f} | {mem} | {data["samples"]} |')
        lines += ['', 'CPU за `docker stats`: 100% = одне логічне ядро, а не весь ноутбук. '
                  'Пам’ять, мережа й дисковий I/O кожного контейнера — у `resources.jsonl`. '
                  'Різниці лічильників PostgreSQL та кешу — у `summary.json`.']
        for service, f in run['faults'].items():
            lines.append(f'* `{service}`: між підтвердженою зупинкою й командою повернення '
                         f'{f["restart_requested"]-f["stopped"]:.2f} с; від команди повернення '
                         f'до спостереження запущеного контейнера — {f["restarted"]-f["restart_requested"]:.2f} с.')
            if f.get('drain_observed_s') is not None:
                lines.append(f'  Поки worker не працював: до {f["max_pending_offline"]} pending. '
                             f'Перша порожня черга після команди повернення: {f["drain_observed_s"]:.2f} с.')
            if f.get('surviving_ingress'):
                lines.append(f'  Через gateway під час зупинки відповів вузол {f["surviving_ingress"]}.')
    if 'verification' in run:
        audit = run['verification']
        lines += ['', f'**Фінальна звірка:** {audit["attempts"]} спроб, {audit["solves"]} унікальних розв’язань, '
                  f'{audit["points"]} балів; перевірено публічних сторінок: {audit["public_pages_checked"]}. '
                  f'Квитанцій без запису: {audit["ack_without_journal"]}; записів без квитанції: {audit["journal_without_ack"]}. '
                  f'Кількість розбіжностей: {len(audit["differences"])}.']
    lines += ['', 'Один відкритий змішаний потік на одній машині. Цей прогін не визначає абсолютну межу '
              'сервера і не замінює контрольованого порівняння одного/двох API чи PostgreSQL/Redis.']
    (directory/'report.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')
