from datetime import timedelta

from tests.integration.catalog_support import PASSWORD, make_stand, now, requires_catalog

pytestmark = requires_catalog


def test_filtered_catalog_does_not_disclose_hidden_drafts():
    stand = make_stand()
    owner = stand.user('organizer', 'organizer')
    start = now() + timedelta(days=1)
    draft = stand.event(owner, start=start, end=start + timedelta(hours=1))
    published = stand.event(owner, start=start, end=start + timedelta(hours=2))
    stand.catalog.event_service.publish_event(published, owner)
    anon = stand.client()
    for state in ['', 'scheduled']:
        response = anon.get('/ui', params={'q': stand.prefix.upper(), 'state': state})
        assert response.status_code == 200
        assert f'/ui/events/{published}' in response.text and f'/ui/events/{draft}' not in response.text
    assert f'/ui/events/{published}' not in anon.get('/ui', params={'state': 'finished'}).text
    assert f'/ui/events/{draft}' in stand.client(owner).get('/ui', params={'state':'draft','q':stand.prefix}).text
    assert anon.get('/ui', params={'state':'invalid'}).status_code == 422


def test_sign_in_returns_to_local_event_without_echoing_password():
    stand = make_stand()
    client = stand.client()
    user = stand.user('viewer')
    denied = client.post('/ui/login', data={'login':user,'password':'private-input-wrong','event_id':'E1'})
    assert denied.status_code == 401 and 'private-input-wrong' not in denied.text
    signed_in = client.post('/ui/login', data={'login':user,'password':PASSWORD,'event_id':'next:E1'},follow_redirects=False)
    assert signed_in.status_code == 303 and signed_in.headers['location'] == '/ui/events/next:E1'
    assert client.get('/assets/ui/app.css').headers['content-type'].startswith('text/css')
    bad = stand.client().post('/ui/login',data={'login':user,'password':PASSWORD,'event_id':'//example.org'},follow_redirects=False)
    assert bad.headers['location'] == '/ui'
