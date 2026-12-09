from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from competition_engine.catalog.pages import TEMPLATES
from competition_engine.contracts.types import EntryKind, EventMode, EventState

from competition_engine.config import Settings
from competition_engine.intake.api import create_intake_app


@pytest.mark.parametrize(('view_path', 'json_path'), [
    ('submissions/history?task_id=A', 'submissions/me?task_id=A'),
    ('monitor/view', 'monitor'),
])
def test_private_pages_require_real_session_and_keep_json_route_unchanged(monkeypatch, view_path, json_path):
    monkeypatch.setenv('DEPLOYMENT_PROFILE', 'integrated')
    monkeypatch.setenv('SESSION_SECRET', 'participant-page-test-secret')
    app = create_intake_app(settings=Settings(DEPLOYMENT_PROFILE='integrated'), run_migrations_on_startup=False)
    with TestClient(app) as client:
        # Заголовок автономного профілю не замінює cookie-сесію; відмова не потребує БД.
        client.headers['X-User-Id'] = 'u1'
        page = client.get(f'/events/E1/{view_path}')
        assert page.status_code == 401 and page.headers['content-type'].startswith('text/html')
        assert 'Увійдіть' in page.text and 'href="/ui"' in page.text
        assert 'id="receipt-' not in page.text and 'id="pending-count"' not in page.text
        api = client.get(f'/events/E1/{json_path}')
        assert api.status_code == 401 and api.json()['reason_code'] == 'unauthenticated'


@pytest.mark.parametrize('integrated', [False, True], ids=['catalog', 'integrated'])
def test_external_page_links_match_the_profile(integrated):
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    event = dict(event_id='E', title='Подія', timezone='UTC', start_at=start, end_at=start + timedelta(hours=1),
                 state=EventState.LIVE, mode=EventMode.TEAM, module_key='ctf', module_version='1')
    context = dict(integrated=integrated, now=start, user={'timezone': 'UTC', 'public_name': 'Олена'})
    detail = TEMPLATES.get_template('event_detail.html').render(
        **context, event=event, entry={'display_name': 'Команда', 'kind': EntryKind.TEAM},
        cards=[{'task_id': 'A'}], tracks=[])
    owner = TEMPLATES.get_template('organizer_dashboard.html').render(
        **context, events=[event], stats={'E': (1, 1, None)}, modules=[])
    assert ('href="/events/E/leaderboard/view"' in detail) == integrated
    assert ('href="/events/E/submissions/history?task_id=A"' in detail) == integrated
    assert ('href="/events/E/monitor/view"' in owner) == integrated
