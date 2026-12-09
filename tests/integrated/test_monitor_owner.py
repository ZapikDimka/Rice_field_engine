"""Перевірка власника через той самий gateway; лише seed другого організатора потребує SQL."""
import os
from uuid import uuid4

import httpx
import pytest

from competition_engine.scoring.db import connect


@pytest.mark.skipif(not os.getenv('INTEGRATED_BASE_URL') or not os.getenv('DEMO_PASSWORD'),
                    reason='потрібні gateway та seed профілю integrated')
def test_another_organizer_cannot_read_demo_monitor():
    user_id = 'monitor-' + uuid4().hex
    with connect() as tx:
        tx.execute("INSERT INTO users(user_id,login,public_name,password_hash,role) "
                   "SELECT %s,%s,'Тест ролі',password_hash,'organizer' FROM users WHERE user_id='org'",
                   (user_id,user_id))
    with httpx.Client(base_url=os.environ['INTEGRATED_BASE_URL']) as client:
        assert client.post('/sessions',json={'login':user_id,'password':os.environ['DEMO_PASSWORD']}).status_code == 201
        denied = client.get('/events/E1/monitor')
        assert denied.status_code == 403 and denied.json()['reason_code'] == 'forbidden'
        assert client.post('/sessions',json={'login':'org','password':os.environ['DEMO_PASSWORD']}).status_code == 201
        allowed = client.get('/events/E1/monitor')
        assert allowed.status_code == 200 and allowed.json()['event_id'] == 'E1'
