"""Повний стенд integrated лише через gateway: каталог → приймання → worker → залік → рейтинг → фіналізація.

Запускається на піднятому compose.integrated.yaml (docs/integrated.md), інакше пропускається:
INTEGRATED_BASE_URL — адреса gateway (з мережі стенда http://gateway), DEMO_PASSWORD — пароль демозаписів seed.
Перевіряє T03 (командний прогрес відкриває наступне завдання), T05 (порядок і бали 120/100),
T08 (повтор з тим самим Idempotency-Key на обох вузлах), дедлайн і фінальний знімок зі станом finished.
"""
import os
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import TypeVar
from uuid import uuid4

import httpx
import pytest

BASE_URL = os.getenv('INTEGRATED_BASE_URL')
PASSWORD = os.getenv('DEMO_PASSWORD')
pytestmark = pytest.mark.skipif(not (BASE_URL and PASSWORD),
                                reason='потрібен піднятий профіль integrated: INTEGRATED_BASE_URL і DEMO_PASSWORD')

START_DELAY_S = int(os.getenv('INTEGRATED_START_DELAY_S', '25'))  # реєстрація закривається на старті (D-04)
DURATION_S = int(os.getenv('INTEGRATED_DURATION_S', '45'))
SCORING = {'first_points': 120, 'base_points': 100, 'decay': 1, 'floor': 1}
FLAG_A, FLAG_B = 'flag-' + uuid4().hex[:8], 'flag-' + uuid4().hex[:8]
T = TypeVar('T')


def z(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def wait_for(probe: Callable[[], T | None], timeout_s: float, what: str, interval_s: float = 0.3) -> T:
    deadline = time.monotonic() + timeout_s
    while True:
        value = probe()
        if value is not None:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f'Не дочекались: {what}')
        time.sleep(interval_s)


class Person:
    """Окремий клієнт із власною cookie-сесією каталогу; фіксує, який вузол відповів."""

    nodes: set[str] = set()

    def __init__(self, login: str):
        self.http = httpx.Client(base_url=BASE_URL, timeout=15,
                                 event_hooks={'response': [self._seen]})
        response = self.http.post('/sessions', json={'login': login, 'password': PASSWORD})
        assert response.status_code == 201, response.text
        self.user_id = response.json()['user_id']
        self.csrf = self.http.cookies['competition_csrf']

    @classmethod
    def _seen(cls, response: httpx.Response) -> None:
        if 'x-ingress-id' in response.headers:
            cls.nodes.add(response.headers['x-ingress-id'])

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.http.get(path, **kwargs)

    def post(self, path: str, json=None, headers=None) -> httpx.Response:
        return self.http.post(path, json=json, headers={'X-CSRF-Token': self.csrf, **(headers or {})})

    def submit(self, task_id: str, answer: str, key: str | None = None) -> httpx.Response:
        return self.post(f'/tasks/{task_id}/submissions', json={'answer': answer},
                         headers={'Idempotency-Key': key or str(uuid4())})

    def verdict(self, receipt: dict) -> str:
        def checked():
            view = self.get(receipt['status_url'])
            assert view.status_code == 200, view.text
            return view.json()['status'] if view.json()['status'] != 'pending' else None
        return wait_for(checked, 30, f'перевірка спроби {receipt["id"]}')

    def access(self, task_id: str) -> str:
        response = self.get(f'/tasks/{task_id}')
        assert response.status_code == 200, response.text
        return response.json()['card']['access_status']


def form_key(person: Person, task_id: str) -> str:
    page = person.get(f'/ui/tasks/{task_id}')
    assert page.status_code == 200, page.text
    form = re.search(r'<form id="submission-form"[^>]*>.*?</form>', page.text, re.S)
    assert form and f'action="/tasks/{task_id}/submissions"' in form[0]
    assert f'name="csrf_token" value="{person.csrf}"' in form[0] and 'name="answer"' in form[0]
    key = re.search(r'name="idempotency_key" value="([^"]+)"', form[0])
    assert key
    return key[1]


def accepted(response: httpx.Response) -> dict:
    assert response.status_code == 202, response.text
    receipt = response.json()
    assert receipt['status'] == 'pending' and receipt['status_url'] == f"/submissions/{receipt['id']}"
    return receipt


def rejected(response: httpx.Response, status: int, reason: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()['reason_code'] == reason


def board(person: Person, event_id: str) -> dict | None:
    response = person.get(f'/events/{event_id}/leaderboard')
    if response.status_code == 404:
        return None
    assert response.status_code == 200, response.text
    return response.json()


def summary(page: dict, names: dict[str, str]) -> dict[str, tuple[int, int, int, int]]:
    return {names[row['entry_id']]: (row['points'], row['firsts'], row['solves'], row['rank'])
            for row in page['rows']}


def test_competition_through_gateway():
    organizer = Person('org')
    start = datetime.now(timezone.utc) + timedelta(seconds=START_DELAY_S)
    end = start + timedelta(seconds=DURATION_S)

    # --- організатор: подія, напрям, два завдання (B відкривається після A), публікація -----------------
    created = organizer.post('/events', json={
        'title': 'Інтеграційна подія ' + uuid4().hex[:6], 'description': 'e2e integrated',
        'timezone': 'Europe/Kyiv', 'start_at': z(start), 'end_at': z(end), 'mode': 'team', 'module_key': 'ctf'})
    assert created.status_code == 201, created.text
    event_id = created.json()['event_id']
    track = organizer.post(f'/events/{event_id}/tracks', json={'title': 'Веб'})
    assert track.status_code == 201, track.text

    def task(title: str, flag: str, **unlock) -> str:
        response = organizer.post(f'/events/{event_id}/tasks', json={
            'track_id': track.json()['track_id'], 'title': title, 'statement': f'Знайдіть прапор {title}',
            'checker_type': 'exact_flag_v1', 'checker_version': '1', 'checker_config': {'expected_answer': flag},
            'scoring_config': SCORING, **unlock})
        assert response.status_code == 201, response.text
        return response.json()['task_id']

    task_a = task('A', FLAG_A, unlock_rule='at_start')
    task_b = task('B', FLAG_B, unlock_rule='after_solve', prerequisite_task_id=task_a)
    published = organizer.post(f'/events/{event_id}/publish')
    assert published.status_code == 200, published.text
    assert published.json()['state'] == 'scheduled'

    # --- реєстрація до старту: G1 = u1 + u2, G2 = u3, G3 = u4 ------------------------------------------
    u1, u2, u3, u4 = (Person(login) for login in ('u1', 'u2', 'u3', 'u4'))
    names = {}
    for person, team in ((u1, 'G1'), (u3, 'G2'), (u4, 'G3')):
        response = person.post(f'/events/{event_id}/entries',
                               json={'action': 'create_team', 'display_name': f'{team}-{event_id[:6]}'})
        assert response.status_code == 201, response.text
        names[response.json()['entry']['entry_id']] = team
        if team == 'G1':
            invite = response.json()['invite_code']
    joined = u2.post(f'/events/{event_id}/entries', json={'action': 'join_team', 'invite_code': invite})
    assert joined.status_code == 201, joined.text
    assert datetime.now(timezone.utc) < start, 'реєстрація мала завершитися до старту; збільшіть INTEGRATED_START_DELAY_S'

    assert 'id="submission-form"' not in u1.get(f'/ui/tasks/{task_a}').text
    rejected(u1.submit(task_a, FLAG_A), 409, 'event_not_open')
    wait_for(lambda: u1.access(task_a) == 'open' or None, START_DELAY_S + 10, 'старт події')

    # --- спроби під час змагання ------------------------------------------------------------------------
    rejected(u3.submit(task_b, FLAG_B), 409, 'task_locked')                    # B закрите без розв'язання A
    locked = u3.get(f'/ui/tasks/{task_b}')
    assert locked.status_code == 200 and 'id="submission-form"' not in locked.text
    preview = organizer.get(f'/ui/tasks/{task_a}')
    assert preview.status_code == 200 and 'id="submission-form"' not in preview.text
    dashboard = organizer.get('/ui/organizer')
    assert dashboard.status_code == 200 and f'href="/events/{event_id}/monitor"' in dashboard.text
    assert u2.verdict(accepted(u2.submit(task_a, 'flag-wrong'))) == 'incorrect'
    assert u1.verdict(accepted(u1.submit(task_a, f'  {FLAG_A}\n'))) == 'correct'  # нормалізація: strip
    assert u2.verdict(accepted(u2.submit(task_a, FLAG_A))) == 'already_solved'

    # T03: зарахований прапор u1 відкриває B напарнику u2 без очікування публікації рейтингу.
    assert u2.access(task_b) == 'open'
    assert u4.access(task_b) == 'locked'
    assert u2.verdict(accepted(u2.submit(task_b, FLAG_B))) == 'correct'

    key = form_key(u3, task_a)
    assert form_key(u3, task_a) != key  # нова форма — окрема логічна спроба
    no_csrf = u3.http.post(f'/tasks/{task_a}/submissions', json={'answer': FLAG_A}, headers={'Idempotency-Key': key})
    rejected(no_csrf, 403, 'forbidden')
    first = accepted(u3.submit(task_a, FLAG_A, key))
    assert u3.verdict(first) == 'correct'
    history_path = f'/events/{event_id}/submissions/history?task_id={task_a}'
    history = u3.get(history_path)
    row_id = f'id="receipt-{first["id"]}"'
    assert history.status_code == 200 and row_id in history.text and 'Правильно' in history.text
    assert f'href="/ui/tasks/{task_a}"' in history.text and f'href="/ui/events/{event_id}"' in history.text
    assert f'href="/events/{event_id}/leaderboard/view"' in history.text and FLAG_A not in history.text
    other_history = u2.get(history_path)
    assert other_history.status_code == 200 and row_id not in other_history.text
    # T08: повтор тієї самої логічної спроби повертає ту саму квитанцію з будь-якого вузла.
    retry_nodes = set()
    for _ in range(4):
        again = u3.submit(task_a, FLAG_A, key)
        assert again.status_code == 200, again.text
        assert again.json()['id'] == first['id'] and again.json()['status'] == 'correct'
        retry_nodes.add(again.headers['x-ingress-id'])
    assert retry_nodes == {'A', 'B'}
    rejected(u3.submit(task_a, 'flag-other', key), 409, 'key_conflict')

    # T05: перший розв'язник отримує first_points, другий — base_points (N=2: max(floor, 100 − 1·0)).
    expected = {'G1': (240, 2, 2, 1), 'G2': (100, 0, 1, 2), 'G3': (0, 0, 0, 3)}
    def live_board():
        page = board(u4, event_id)
        return page if page is not None and summary(page, names) == expected else None
    live = wait_for(live_board, 20, 'знімок рейтингу під час змагання')
    assert live['final'] is False and live['total_entries'] == 3

    # --- дедлайн і фіналізація ---------------------------------------------------------------------------
    time.sleep(max(0.0, (end - datetime.now(timezone.utc)).total_seconds()) + 0.5)
    rejected(u4.submit(task_a, FLAG_A), 409, 'event_closed')
    closed = u3.get(f'/ui/tasks/{task_a}')
    assert closed.status_code == 200 and 'id="submission-form"' not in closed.text
    assert 'id="submission-history"' in closed.text
    after = u3.submit(task_a, FLAG_A, key)   # повтор за ключем після дедлайну — та сама квитанція
    assert after.status_code == 200 and after.json()['id'] == first['id'], after.text

    def finished():
        state = organizer.get(f'/events/{event_id}').json()['state']
        return state if state == 'finished' else None
    wait_for(finished, 60, 'стан finished після дедлайну', interval_s=1)
    final = board(u4, event_id)
    assert final['final'] is True
    assert summary(final, names) == expected
    assert sum(row['points'] for row in final['rows']) == 340

    monitor = organizer.get(f'/events/{event_id}/monitor')
    assert monitor.status_code == 200, monitor.text
    assert (monitor.json()['pending_count'], monitor.json()['processing_error_count']) == (0, 0)
    monitor_page = organizer.get(f'/events/{event_id}/monitor/view')
    assert monitor_page.status_code == 200 and monitor_page.headers['cache-control'] == 'no-store'
    assert 'id="pending-count">0</strong>' in monitor_page.text
    assert 'id="processing-error-count">0</strong>' in monitor_page.text
    snapshot_at = monitor.json()['latest_snapshot_at'].replace('Z', '+00:00')
    assert f'id="latest-snapshot"><time datetime="{snapshot_at}"' in monitor_page.text
    leaderboard_html = u4.get(f'/events/{event_id}/leaderboard/view')
    assert leaderboard_html.status_code == 200 and f'href="/ui/events/{event_id}"' in leaderboard_html.text
    assert 'Фінальний' in leaderboard_html.text
    for row in final['rows']:
        assert row['display_name'] in leaderboard_html.text and row['entry_id'] not in leaderboard_html.text
    assert 'competition_submissions_received_total' in organizer.get('/metrics').text
    assert 'competition_snapshot_cache_hits_total' in organizer.get('/metrics/leaderboard').json()
    assert Person.nodes == {'A', 'B'}
