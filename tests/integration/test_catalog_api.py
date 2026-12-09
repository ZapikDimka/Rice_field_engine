"""HTTP-поверхня каталогу: сесії, T01 (зміни лише власника + аудит), участь, модулі, HTML-форми."""
from datetime import timedelta
from html.parser import HTMLParser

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
    assert [(m['module_key'], m['version'], m['checker_types']) for m in body['items']] == [
        ('ctf', '1', ['exact_flag_v1']), ('numeric', '1', ['numeric_v1'])]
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


class FormDefaults(HTMLParser):
    """Читає значення input, select і textarea з однієї іменованої форми, як звичайний клієнт."""

    def __init__(self, page, form_id):
        super().__init__()
        self.form_id = form_id
        self.active = False
        self.select = self.textarea = None
        self.values = {}
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self.active = attrs.get('id') == self.form_id
        if not self.active:
            return
        if tag == 'input':
            self.values[attrs['name']] = attrs.get('value', '')
        elif tag == 'select':
            self.select = attrs['name']
        elif tag == 'option' and (self.select not in self.values or 'selected' in attrs):
            self.values[self.select] = attrs['value']
        elif tag == 'textarea':
            self.textarea = attrs['name']
            self.values[self.textarea] = ''

    def handle_data(self, text):
        if self.textarea is not None:
            self.values[self.textarea] += text

    def handle_endtag(self, tag):
        if tag == 'select':
            self.select = None
        elif tag == 'textarea':
            self.textarea = None
        elif tag == 'form':
            self.active = False


def test_html_dst_occurrences_roundtrip_in_event_and_task_forms(stand):
    client = stand.client(stand.user('org', 'organizer'))
    path = '/ui/organizer/events'
    form = FormDefaults(client.get(path + '/new').text, 'event-form').values
    repeated = '2026-10-25T03:30:17.123'
    form.update(title='Переведення годинника', timezone='Europe/Kyiv', start_at=repeated, end_at=repeated)
    assert client.post(path, data=form).status_code == 422
    form.update(start_at_fold='0', end_at_fold='1')
    created = client.post(path, data=form, follow_redirects=False)
    assert created.status_code == 303, created.text
    edit_path = created.headers['location']
    event_id = edit_path.rsplit('/', 1)[1]
    saved = FormDefaults(client.get(edit_path).text, 'event-form').values
    assert [saved[k] for k in ('start_at', 'start_at_fold', 'end_at', 'end_at_fold')] == [repeated, '0', repeated, '1']
    assert client.post(edit_path, data=saved, follow_redirects=False).status_code == 303
    view = client.get(f'/events/{event_id}').json()
    assert (view['start_at'], view['end_at']) == ('2026-10-25T00:30:17.123000Z', '2026-10-25T01:30:17.123000Z')

    assert client.post(edit_path + '/tracks', data={'csrf_token': form['csrf_token'], 'title': 'Напрям'}).is_success
    task = FormDefaults(client.get(edit_path).text, 'task-form').values
    task.update(title='B', expected_answer='secret-B', unlock_rule='at_time', opens_at='2026-10-25T03:15')
    # Старий HTML-клієнт не передавав поля балів і має отримати ті самі стандартні значення.
    for field in ('first_points', 'base_points', 'decay', 'floor'):
        del task[field]
    assert client.post(edit_path + '/tasks', data=task).status_code == 422
    for fold in ('0', '1'):
        gap = client.post(edit_path + '/tasks', data=task | {'opens_at': '2026-03-29T03:15', 'opens_at_fold': fold})
        assert gap.status_code == 422 and 'не існує' in gap.text
    assert client.post(edit_path + '/tasks', data=task | {'opens_at_fold': '1'}).is_success
    task_id = client.get(f'/events/{event_id}/tasks').json()['items'][0]['task_id']
    saved = FormDefaults(client.get(edit_path, params={'edit_task': task_id}).text, 'task-form').values
    assert (saved['opens_at'], saved['opens_at_fold'], saved['expected_answer']) == ('2026-10-25T03:15', '1', '')
    assert client.post(edit_path + '/tasks', data=saved | {'expected_answer': 'secret-B'}).is_success
    preview = client.get(f'/tasks/{task_id}/preview').json()
    assert preview['opens_at'] == '2026-10-25T01:15:00Z'
    assert preview['scoring_config'] == {'first_points': 120, 'base_points': 100, 'decay': 1, 'floor': 1}


def test_draft_task_form_validates_persists_and_freezes_scoring(stand):
    owner = stand.user('org', 'organizer')
    client = stand.client(owner)
    start = now() + timedelta(hours=1)
    event_id = stand.event(owner, start=start, end=start + timedelta(days=1))
    stand.track(owner, event_id)
    path = f'/ui/organizer/events/{event_id}'
    form = FormDefaults(client.get(path).text, 'task-form').values
    form.update(title='Бали', expected_answer='secret-scoring', first_points='375', base_points='210', decay='6', floor='0')
    for invalid in ({'first_points': '1'}, {'floor': '211'}, {'decay': '-1'}, {'decay': '1.5'}, {'floor': ''}):
        assert client.post(path + '/tasks', data=form | invalid).status_code == 422
    partial = form.copy()
    del partial['decay']
    assert client.post(path + '/tasks', data=partial).status_code == 422
    assert client.get(f'/events/{event_id}/tasks').json()['items'] == []
    created = client.post(path + '/tasks', data=form)
    assert created.status_code == 200 and '375 першому, 210 другому, −6 за кожного наступного, мінімум 0' in created.text

    task_id = client.get(f'/events/{event_id}/tasks').json()['items'][0]['task_id']
    editable = FormDefaults(client.get(path, params={'edit_task': task_id}).text, 'task-form').values
    assert {k: editable[k] for k in ('first_points', 'base_points', 'decay', 'floor')} == {
        'first_points': '375', 'base_points': '210', 'decay': '6', 'floor': '0'}
    edited = editable | {'expected_answer': 'new-secret', 'decay': '7'}
    assert client.post(path + '/tasks', data=edited).is_success
    csrf = {'csrf_token': form['csrf_token']}
    uploaded = client.post(f'/ui/organizer/tasks/{task_id}/attachments', data=csrf,
                           files={'file': ('hint.txt', b'catalog hint', 'text/plain')})
    assert uploaded.status_code == 200 and 'hint.txt' in uploaded.text and 'ready' in uploaded.text
    published = client.post(path + '/publish', data=csrf)
    frozen = '375 першому, 210 другому, −7 за кожного наступного, мінімум 0'
    assert published.status_code == 200 and frozen in published.text and 'id="task-form"' not in published.text
    assert client.post(path + '/tasks', data=edited | {'decay': '9'}).status_code == 409
    points = {'first_points': 375, 'base_points': 210, 'decay': 7, 'floor': 0}
    assert client.get(f'/tasks/{task_id}/preview').json()['scoring_config'] == points
    version = client.get(f'/events/{event_id}').json()['config_version']
    assert stand.catalog.task_config_reader.get_config(task_id, version).scoring_config.model_dump() == points

    player = stand.user('p')
    stand.join(event_id, player, at=now())
    participant = stand.client(player)
    assert 'перший отримає 375' in participant.get(f'/ui/events/{event_id}').text
    assert 'перший отримає 375' in participant.get(f'/ui/tasks/{task_id}').text


def test_live_event_page_shows_team_progress_in_html(stand):
    live = live_event(stand, members={'u2': 'Зелена', 'u3': 'Зелена'})
    client = stand.client()
    client.post('/ui/login', data={'login': stand.id('u3'), 'password': PASSWORD})
    page = client.get(f'/ui/events/{live.event_id}').text
    assert 'Зелена' in page and 'після розв’язання «A»' in page
