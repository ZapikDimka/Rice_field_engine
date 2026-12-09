"""Пошук підтвердженої межі *локального* integrated, не довільного HTTP-сервера."""
import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from uuid import uuid4

from integrated import Experiment, ROOT, dump


def locate(trial, step, ceiling):
    """Кожна точка тільки на сітці. Один провал дискваліфікує її, для переможця потрібні 3/3."""
    passes = Counter()
    rejected = set()
    def attempt(rate):
        ok = trial(rate)
        if ok:
            passes[rate] += 1
        else:
            rejected.add(rate)
        return ok

    # Розширюємо діапазон до першого провалу або безпечної стелі генератора.
    rate = min(ceiling, max(step, (50 // step) * step))
    while attempt(rate) and rate < ceiling:
        rate = min(ceiling, 2 * rate)
    while True:
        upper = min(rejected, default=ceiling+step)
        lower = max((n for n in passes if n < upper), default=0)
        if upper-lower > step:
            attempt(lower + ((upper-lower)//(2*step))*step)
        elif lower and passes[lower] < 3:
            attempt(lower)
        else:
            return lower or None, upper if upper <= ceiling else None


def observe(target, args):
    exp = Experiment(argparse.Namespace(rate=target, users=args.users, seconds=60, burst=args.burst,
                                        faults='none', keep=False, api_kill=False, cold_restart=False))
    exp.run()
    data = exp.report
    if data.get('k6_exit') not in (0,99) or 'verification' not in data:
        raise RuntimeError(f'Неповний дослід {exp.name}; не класифікуємо це як межу сервера')
    metrics = data['k6_metrics']
    started = sum(metrics[k]['count'] for k in ('mix_submit','mix_board','mix_catalog'))
    complete_plan = started >= target*60 - 1
    raw = json.loads((exp.out/'k6-summary.json').read_text(encoding='utf-8'))
    reasons = [f'{metric}: {limit}' for metric,row in raw.items() for limit,check in row.get('thresholds',{}).items()
               if not check['ok']]
    if not complete_plan: reasons.append('не подано заплановані операції')
    if not data['verification']['ok']: reasons.append('розбіжність між квитанціями, журналом або рейтингом')
    if not data['passed'] and not reasons: reasons.append('не пройдена перевірка драйвера')
    return {'run_id':exp.name, 'target':target, 'started_ops_s':started/60,
            'passed':data['passed'] and complete_plan,'failure_reasons':reasons,
            'receipt_p95_ms':metrics['baseline_receipt_ms']['p(95)'],
            'freshness_p95_ms':metrics['baseline_freshness_ms']['p(95)'],
            'technical_error_fraction':metrics['tech_failures']['rate'],
            'dropped':metrics.get('dropped_iterations',{}).get('count',0),
            'api_a_cpu':data['resources']['api-a']['mean_cpu_percent'],
            'api_b_cpu':data['resources']['api-b']['mean_cpu_percent'],
            'worker_cpu':data['resources']['worker']['mean_cpu_percent'],
            'generator_cpu':data['resources']['k6']['mean_cpu_percent'],
            'queue_peak':data['queue']['max_pending'], 'audit_ok':data['verification']['ok']}


def write_report(out, result):
    dump(out/'capacity.json', result)
    lines = ['# Межа змішаного навантаження integrated', '',
             f'Здоровий стенд: {result["users"]} учасників, {result["burst"]} завантажень у стартовій хвилі; '
             'кожна точка — свіжа БД, 60 с k6, 60/30/10, та сама конфігурація CPU. '
             'Ціль вимірюється в логічних операціях/с, а не в одночасних користувачах.', '',
             '|Ціль|Факт, старт/с|p95 квитанції, мс|p95 видимості, мс|Пропущено|Макс. pending|Звірка|Пороги|',
             '|---:|---:|---:|---:|---:|---:|---|---|']
    for t in result['trials']:
        lines.append(f'|[{t["target"]}](../{t["run_id"]}/report.md)|{t["started_ops_s"]:.2f}|'
                     f'{t["receipt_p95_ms"]:.1f}|{t["freshness_p95_ms"]:.1f}|{t["dropped"]}|{t["queue_peak"]}|'
                     f'{"так" if t["audit_ok"] else "ні"}|{"пройдено" if t["passed"] else "не пройдено"}|')
    if result['complete']:
        best, higher = result['confirmed_ops_s'],result['higher_failed_ops_s']
        lines.append(f'\nПідтверджено 3/3: **{best} оп./с**.' if best else '\nЖодної сходинки не підтверджено тричі.')
        lines.append(f'Найближча вища непідтверджена сходинка: **{higher} оп./с**.' if higher else
                     'Досягнута верхня межа пошуку; абсолютного насичення не визначено.')
    else:
        lines.append('\nДослід не завершено; остаточну межу не встановлено.')
    lines.append(f'Крок {result["step"]} оп./с. Критерії: нуль пропущених ітерацій, технічні помилки <1%, '
                 'p95 квитанції ≤500 мс і свіжості ≤5 с, порожня черга та успішна незалежна звірка. '
                 'Це оцінка за припущення, що з більшим навантаженням пороги не стають легшими. '
                 'Разовий провал — не доказ фізичної стелі; рівні між точками не перевірялися.')
    (out/'report.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--step',type=int,default=10,help='Роздільність пошуку, оп./с')
    p.add_argument('--ceiling',type=int,default=250,help='Безпечна локальна межа пошуку, оп./с')
    p.add_argument('--users',type=int,default=80)
    p.add_argument('--burst',type=int,default=16)
    a=p.parse_args()
    if not (1<=a.step<=a.ceiling<=250 and a.ceiling%a.step==0 and 16<=a.users<=500 and 2<=a.burst<=min(a.users,64)):
        p.error('Потрібні додатний крок і кратна йому стеля ≤250; 16–500 учасників, burst 2–64 ≤ users.')
    out=ROOT/'load'/'results'/('capacity-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid4().hex[:6])
    out.mkdir(parents=True)
    result={**vars(a),'complete':False,'trials':[]}
    print(f'Пошук місткості: {out}',flush=True)
    def trial(rate):
        row=observe(rate,a)
        result['trials'].append(row)
        write_report(out,result)
        print(f'Сходинка {rate}: {"OK" if row["passed"] else "FAIL"}, p95 {row["receipt_p95_ms"]:.1f} мс, '
              f'пропущено {row["dropped"]}.',flush=True)
        return row['passed']
    try:
        best, higher=locate(trial,a.step,a.ceiling)
        result.update(complete=True,confirmed_ops_s=best,higher_failed_ops_s=higher)
    finally:
        write_report(out,result)
    print(f'Підсумок місткості: {out/"report.md"}',flush=True)
    return 0 if best is not None else 1


if __name__=='__main__':
    raise SystemExit(main())
