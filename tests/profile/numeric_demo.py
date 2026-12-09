"""Окремий числовий турнір T11 через HTTP. Даних у БД цей клієнт напряму не створює."""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import httpx


def created(response):
    if response.status_code != 201:
        raise RuntimeError(f'{response.request.url.path}: очікували 201, отримали {response.status_code}')
    return response.json()


@contextmanager
def session(login, base_url='http://gateway'):
    with httpx.Client(base_url=base_url, timeout=15, trust_env=False) as client:
        created(client.post('/sessions', json={'login': login, 'password': os.environ['DEMO_PASSWORD']}))
        client.headers['X-CSRF-Token'] = client.cookies['competition_csrf']
        yield client


def provision(org, players, start_delay, duration):
    start = datetime.now(timezone.utc) + timedelta(seconds=start_delay)
    end = start + timedelta(seconds=duration)
    event = created(org.post('/events', json={
        'title': 'Числова вікторина · ' + uuid4().hex[:6], 'description': 'Два завдання з вимірювань та одиниць часу.',
        'timezone': 'Europe/Kyiv', 'start_at': start.isoformat().replace('+00:00', 'Z'),
        'end_at': end.isoformat().replace('+00:00', 'Z'), 'mode': 'individual', 'module_key': 'numeric'}))
    base = '/events/' + event['event_id']
    track = created(org.post(base+'/tracks', json={'title':'Прикладна математика'}))['track_id']

    def task(title, statement, checker, first, ordinary, rule):
        return created(org.post(base+'/tasks',json={
            'track_id':track, 'title':title, 'statement':statement, 'checker_type':'numeric_v1', 'checker_version':'1',
            'checker_config':checker, 'scoring_config':{'first_points':first,'base_points':ordinary,'decay':1,'floor':1},
            **rule}))['task_id']

    a = task('Середнє двох вимірів', 'Знайдіть середнє значення 7.20 та 7.45. Допустима абсолютна похибка — 0.005.',
             {'expected_answer':'7.325','absolute_tolerance':'0.005'},85,65,{'unlock_rule':'at_start'})
    b = task('Переведення часу', 'Скільки хвилин у двох з половиною годинах? Потрібна точна відповідь.',
             {'expected_answer':'150'},50,30,{'unlock_rule':'after_solve','prerequisite_task_id':a})
    published = org.post(base+'/publish')
    published.raise_for_status()
    entries = [created(player.post(base+'/entries',json={'action':'individual'}))['entry']['entry_id']
               for player in players]
    return event['event_id'], a, b, entries, start, end


if __name__ == '__main__':
    if os.getenv('DEPLOYMENT_PROFILE') != 'integrated':
        raise SystemExit('Запустіть команду у власному демостенді integrated.')
    with ExitStack() as stack:
        org, u1, u2 = (stack.enter_context(session(login)) for login in ('org','u1','u2'))
        eid, a, b, _, start, _ = provision(org,[u1,u2],10,3600)
    print(f'Демо на одну годину. Подія: /ui/events/{eid}; старт: {start:%H:%M:%S UTC}')
    print(f'Увійдіть як u1 або u2. Перше завдання: /ui/tasks/{a}; залежне: /ui/tasks/{b}')
