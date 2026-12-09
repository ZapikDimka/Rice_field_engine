"""Перевірка власника через той самий gateway; лише seed другого організатора потребує SQL."""
import os
from uuid import uuid4

import httpx
import pytest

from competition_engine.scoring.db import connect


def assert_monitor_denied(response, status):
    assert response.status_code == status
    assert response.headers['content-type'].startswith('text/html')
    assert response.headers['cache-control'] == 'no-store'
    assert 'role="alert"' in response.text
    for field in ('pending-count', 'processing-error-count', 'oldest-pending', 'latest-snapshot'):
        assert f'id="{field}"' not in response.text


@pytest.mark.skipif(not os.getenv('INTEGRATED_BASE_URL') or not os.getenv('DEMO_PASSWORD'),
                    reason='потрібні gateway та seed профілю integrated')
def test_another_organizer_cannot_read_demo_monitor():
    user_id = 'monitor-' + uuid4().hex
    with connect() as tx:
        tx.execute("INSERT INTO users(user_id,login,public_name,password_hash,role) "
                   "SELECT %s,%s,'Тест ролі',password_hash,'organizer' FROM users WHERE user_id='org'",
                   (user_id, user_id))
    password = os.environ['DEMO_PASSWORD']
    try:
        with httpx.Client(base_url=os.environ['INTEGRATED_BASE_URL']) as client:
            monitor = '/events/E1/monitor'
            assert_monitor_denied(client.get(monitor + '/view', headers={'X-User-Id': 'org'}), 401)
            for login in ('u1', user_id):
                assert client.post('/sessions', json={'login': login, 'password': password}).status_code == 201
                denied = client.get(monitor)
                assert denied.status_code == 403 and denied.json()['reason_code'] == 'forbidden'
                assert_monitor_denied(client.get(monitor + '/view'), 403)
            assert client.post('/sessions', json={'login': 'org', 'password': password}).status_code == 201
            assert_monitor_denied(client.get(f'/events/{uuid4().hex}/monitor/view'), 404)
            allowed = client.get(monitor)
            assert allowed.status_code == 200 and allowed.json()['event_id'] == 'E1'
            page = client.get(monitor + '/view')
            assert page.status_code == 200 and page.headers['cache-control'] == 'no-store'
            for field in ('pending-count', 'processing-error-count', 'oldest-pending', 'latest-snapshot'):
                assert f'id="{field}"' in page.text
            assert 'F5' in page.text and 'href="/ui/organizer/events/E1"' in page.text
    finally:
        with connect() as tx:
            tx.execute('DELETE FROM users WHERE user_id=%s', (user_id,))
