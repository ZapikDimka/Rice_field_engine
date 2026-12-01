"""HTTP-поверхня каталогу: сесії, T01 (зміни лише власника + аудит), участь, модулі, HTML-форми."""
from datetime import timedelta

import pytest

from competition_engine.catalog.auth import CSRF_COOKIE, SESSION_COOKIE
from tests.integration.catalog_support import requires_catalog, PASSWORD, live_event, make_stand, now, validate

pytestmark = requires_catalog


@pytest.fixture
def stand():
    return make_stand()


def event_body(start, end, **extra):
    return {'title': 'Тест', 'description': '', 'timezone': 'Europe/Kyiv', 'mode': 'team', 'module_key': 'ctf',
            'start_at': start.strftime('%Y-%m-%dT%H:%M:%SZ'), 'end_at': end.strftime('%Y-%m-%dT%H:%M:%SZ'), **extra}


def test_sessions_cookies_csrf_and_timezone(stand):
    user = stand.user('p1')
    anonymous = stand.client()
    bad = anonymous.post('/sessions', json={'login': user, 'password': 'wrong'})
    assert bad.status_code == 401 and bad.json()['reason_code'] == 'unauthenticated'
    validate('ErrorResponse', bad.json())
    client = stand.client(user)
    assert client.cookies[SESSION_COOKIE] and client.cookies[CSRF_COOKIE]
    assert client.patch('/me', json={'timezone': 'Asia/Tokyo'}).json()['timezone'] == 'Asia/Tokyo'
    assert client.patch('/me', json={'timezone': 'Nowhere/City'}).status_code == 422
    no_csrf = client.patch('/me', json={'timezone': 'UTC'}, headers={'X-CSRF-Token': 'forged'})
    assert no_csrf.status_code == 403 and no_csrf.json()['reason_code'] == 'forbidden'
    revoked = client.cookies[SESSION_COOKIE]
    assert client.delete('/sessions/current').status_code == 204
    replay = stand.client()
    replay.cookies.set(SESSION_COOKIE, revoked)
    assert replay.get(f'/events/{user}/tasks').json()['reason_code'] == 'unauthenticated'


def test_t01_only_owner_changes_and_audit_keeps_request_ids(stand):
    owner, rival, player = stand.user('org', 'organizer'), stand.user('rival', 'organizer'), stand.user('p')
    org, other, part = stand.client(owner), stand.client(rival), stand.client(player)
    start, end = now() + timedelta(days=1), now() + timedelta(days=2)

    assert stand.client().post('/events', json=event_body(start, end)).status_code == 401
    assert part.post('/events', json=event_body(start, end)).json()['reason_code'] == 'forbidden'
    created = org.post('/events', json=event_body(start, end), headers={'X-Request-ID': 'req-create'})
    assert created.status_code == 201
    validate('EventView', created.json())
    event = created.json()['event_id']
    assert created.json()['state'] == 'draft' and created.json()['module_version'] == '1'

    # Чернетку не видно нікому, крім власника.
    assert stand.client().get(f'/events/{event}').status_code == 404
    assert event not in [e['event_id'] for e in stand.client().get('/events').json()['items']]
    assert other.patch(f'/events/{event}', json={'title': 'x'}).status_code == 404
    track = org.post(f'/events/{event}/tracks', json={'title': 'Реверс'}).json()['track_id']
    task = org.post(f'/events/{event}/tasks', headers={'X-Request-ID': 'req-task'}, json={
        'track_id': track, 'title': 'A', 'statement': 'Умова', 'checker_type': 'exact_flag_v1',
        'checker_version': '1', 'checker_config': {'expected_answer': 'flag-A'},
        'scoring_config': {'first_points': 120, 'base_points': 100, 'decay': 1, 'floor': 1},
        'unlock_rule': 'at_start'})
    assert task.status_code == 201 and 'flag-A' not in task.text
    validate('TaskAdminView', task.json())

    published = org.post(f'/events/{event}/publish', headers={'X-Request-ID': 'req-publish'})
    assert published.status_code == 200 and published.json()['state'] == 'scheduled'
    assert org.post(f'/events/{event}/publish').json()['reason_code'] == 'invalid_transition'
    for client in (other, part):
        denied = client.patch(f'/events/{event}', json={'title': 'Захоплено'})
        assert denied.status_code == 403 and denied.json()['reason_code'] == 'forbidden'
        assert client.post(f'/events/{event}/publish').status_code == 403
    assert stand.client().get(f'/events/{event}').json()['title'] == 'Тест'

    # FR-05: після публікації — лише тексти; розклад і правила зафіксовані.
    frozen = org.patch(f'/events/{event}', json={'start_at': (start + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')})
    assert frozen.status_code == 409 and frozen.json()['reason_code'] == 'invalid_transition'
    assert org.patch(f'/events/{event}', json={'description': 'Уточнення'}).status_code == 200
    task_id = task.json()['task_id']
    assert org.patch(f'/tasks/{task_id}', json={'statement': 'Нова умова'}).json()['statement'] == 'Нова умова'
    assert org.put(f'/tasks/{task_id}', json={
        'track_id': track, 'title': 'A', 'statement': '', 'checker_type': 'exact_flag_v1', 'checker_version': '1',
        'checker_config': {'expected_answer': 'x'},
        'scoring_config': {'first_points': 120, 'base_points': 100, 'decay': 1, 'floor': 1},
        'unlock_rule': 'at_start'}).status_code == 409
    assert org.get(f'/tasks/{task_id}/preview').status_code == 200
    assert part.get(f'/tasks/{task_id}/preview').status_code == 403

    actions = stand.audit(event)
    assert [a for a, _, _ in actions] == ['event_created', 'task_saved', 'event_published', 'event_edited', 'task_saved']
    assert {a: r for a, _, r in actions if r.startswith('req-')} == {
        'event_created': 'req-create', 'task_saved': 'req-task', 'event_published': 'req-publish'}
    assert {actor for _, actor, _ in actions} == {owner}


def test_registration_teams_and_invites(stand):
    owner = stand.user('org', 'organizer')
    event = stand.event(owner, start=now() + timedelta(hours=2), end=now() + timedelta(days=1))
    clients = {label: stand.client(stand.user(label)) for label in ('a', 'b', 'c')}
    assert clients['a'].post(f'/events/{event}/entries', json={'action': 'create_team', 'display_name': 'X'}
                             ).status_code == 404  # чернетка
    stand.catalog.event_service.publish_event(event, owner)
    created = clients['a'].post(f'/events/{event}/entries', json={'action': 'create_team', 'display_name': 'Синя'})
    assert created.status_code == 201
    validate('EntryRegistration', created.json())
    code = created.json()['invite_code']
    assert clients['a'].post(f'/events/{event}/entries', json={'action': 'individual'}).status_code in (409, 422)
    wrong_mode = clients['c'].post(f'/events/{event}/entries', json={'action': 'individual'})
    assert wrong_mode.status_code == 422
    joined = clients['b'].post(f'/events/{event}/entries', json={'action': 'join_team', 'invite_code': code})
    assert joined.status_code == 201 and 'invite_code' not in joined.json()
    assert joined.json()['entry'] == created.json()['entry']
    assert clients['b'].post(f'/events/{event}/entries', json={'action': 'join_team', 'invite_code': code}
                             ).json()['reason_code'] == 'invalid_transition'
    assert clients['c'].post(f'/events/{event}/entries', json={'action': 'join_team', 'invite_code': 'nope'}
                             ).status_code == 404
    assert stand.client(owner).post(f'/events/{event}/entries', json={'action': 'create_team', 'display_name': 'O'}
                                    ).status_code == 403
    # Остання людина виходить — команда зникає разом з кодом.
    assert clients['b'].delete(f'/events/{event}/entries/me').status_code == 204
    assert clients['a'].delete(f'/events/{event}/entries/me').status_code == 204
    assert clients['c'].post(f'/events/{event}/entries', json={'action': 'join_team', 'invite_code': code}
                             ).status_code == 404
    assert any(a == 'team_joined' for a, _, _ in stand.audit(event))


def test_modules_are_listed_for_organizers_only(stand):
    org = stand.client(stand.user('org', 'organizer'))
    body = org.get('/modules').json()
    validate('Modules', body)
    assert [(m['module_key'], m['checker_types']) for m in body['items']] == [('ctf', ['exact_flag_v1'])]
    assert stand.client(stand.user('p')).get('/modules').status_code == 403
    assert stand.client().get('/health/ready').json() == {'status': 'ok'}


def test_html_forms_use_event_timezone_and_csrf(stand):
    owner = stand.user('org', 'organizer', zone='Europe/Kyiv')
    client = stand.client()
    login = client.post('/ui/login', data={'login': owner, 'password': PASSWORD}, follow_redirects=False)
    assert login.status_code == 303 and 'Вхід' not in client.get('/ui').text
    csrf = client.cookies[CSRF_COOKIE]
    form = {'csrf_token': csrf, 'title': 'Форма', 'description': '', 'timezone': 'Europe/Kyiv', 'mode': 'team',
            'module_key': 'ctf', 'start_at': '2027-12-01T20:00', 'end_at': '2027-12-02T20:00'}
    assert client.post('/ui/organizer/events', data={**form, 'csrf_token': 'forged'}).status_code == 403
    created = client.post('/ui/organizer/events', data=form, follow_redirects=False)
    assert created.status_code == 303
    event_id = created.headers['location'].rsplit('/', 1)[1]
    view = stand.catalog.event_service.get_event(event_id, owner)
    assert view.start_at.strftime('%Y-%m-%dT%H:%M:%SZ') == '2027-12-01T18:00:00Z'
    gap = client.post('/ui/organizer/events', data={**form, 'start_at': '2027-03-28T03:30'})
    assert gap.status_code == 422 and 'не існує' in gap.text
    page = client.get(f'/ui/organizer/events/{event_id}')
    assert page.status_code == 200 and 'id="event-form"' in page.text and '2027-12-01T20:00' in page.text


def test_live_event_page_shows_team_progress_in_html(stand):
    live = live_event(stand, members={'u2': 'Зелена', 'u3': 'Зелена'})
    client = stand.client()
    client.post('/ui/login', data={'login': stand.id('u3'), 'password': PASSWORD})
    page = client.get(f'/ui/events/{live.event_id}').text
    assert 'Зелена' in page and 'після розв’язання «A»' in page
