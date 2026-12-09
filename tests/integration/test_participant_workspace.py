from datetime import timedelta
import re

import pytest

from competition_engine.catalog.auth import CSRF_COOKIE
from tests.integration.catalog_support import entry_of, live_event, make_stand, now, requires_catalog

pytestmark = requires_catalog


def test_task_board_uses_the_current_entry_not_global_solves():
    stand = make_stand()
    live = live_event(stand, members={'a': 'Клен', 'b': 'Клен', 'c': 'Дуб'})
    stand.progress.mark_solved(live.event_id, entry_of(live.event_id, stand.id('a')), live.tasks['A'])
    path = f'/ui/events/{live.event_id}'
    dependent = f'/ui/tasks/{live.tasks["B"]}'
    teammate, rival = stand.client(stand.id('b')), stand.client(stand.id('c'))
    page = teammate.get(path)
    assert page.status_code == 200 and 'Клен' in page.text
    assert 'id="entry-progress" value="1" max="3"' in page.text
    assert f'href="{dependent}"' in page.text and 'Умова B' in teammate.get(dependent).text
    other = rival.get(path).text
    assert 'id="entry-progress" value="0" max="3"' in other and 'після розв’язання «A»' in other
    locked = rival.get(dependent)
    assert locked.status_code == 200 and 'Умова B' not in locked.text and 'id="submission-form"' not in locked.text
    assert f'href="/ui/tasks/{live.tasks["A"]}"' in locked.text
    preview = stand.client(live.owner).get(dependent).text
    assert 'Перегляд власника' in preview and 'Умова B' in preview and 'id="submission-form"' not in preview
    assert dependent not in stand.client().get(path).text


@pytest.mark.parametrize('mode', ['team', 'individual'])
def test_registration_forms_follow_event_mode_and_keep_invite_private(mode):
    stand = make_stand()
    owner = stand.user('org', 'organizer')
    start = now() + timedelta(hours=1)
    event = stand.event(owner, start=start, end=start + timedelta(hours=1), mode=mode)
    stand.catalog.event_service.publish_event(event, owner)
    path = f'/ui/events/{event}'
    assert f'href="/ui/login?event_id={event}"' in stand.client().get(path).text
    player = stand.client(stand.user('a'))
    form = player.get(path).text
    action = 'create_team' if mode == 'team' else 'individual'
    assert f'name="action" value="{action}"' in form
    assert ('name="action" value="join_team"' in form) == (mode == 'team')
    data = {'action': action, 'display_name': 'Клен'}
    assert player.post(path + '/entry', data=data).status_code == 403
    created = player.post(path + '/entry', data=data | {'csrf_token': player.cookies[CSRF_COOKIE]})
    assert created.status_code == 201 and 'Клен' in created.text
    assert 'no-store' in created.headers['Cache-Control']
    if mode == 'team':
        code = re.search(r'<code>([\w-]+)</code>', created.text)[1]
        assert code not in player.get(path).text
        teammate = stand.client(stand.user('b'))
        joined = teammate.post(path + '/entry', data={'action': 'join_team', 'invite_code': code,
                                                      'csrf_token': teammate.cookies[CSRF_COOKIE]})
        assert joined.status_code == 201 and 'Клен' in joined.text and code not in joined.text
    left = player.post(path + '/leave', data={'csrf_token': player.cookies[CSRF_COOKIE]}, follow_redirects=False)
    assert left.status_code == 303 and left.headers['location'] == path
    assert 'id="entry-form"' in player.get(path).text
