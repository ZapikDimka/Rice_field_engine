"""Тільки одноразова БД: справжній HTTP-запит очікує автентифікацію довше за залишок часу події."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from competition_engine.scoring.db import connect
from tests.integrated.test_integrated_flow import Person, SCORING, accepted, rejected, wait_for, z

pytestmark = pytest.mark.skipif(os.getenv('LOCAL_DEADLINE_LOCK_TEST') != '1'
                                or os.getenv('INTEGRATED_BASE_URL') != 'http://gateway',
                                reason='навмисне блокує сесії лише у виділеному тестовому Compose')


def test_received_before_finish_commits_after_another_node_drains():
    org, player = Person('org'), Person('u1')
    start = datetime.now(timezone.utc) + timedelta(seconds=5)
    end = start + timedelta(seconds=5)
    event = org.post('/events',json={'title':'Перевірка межі','description':'Тест із затримкою автентифікації',
                     'mode':'individual','timezone':'UTC','start_at':z(start),'end_at':z(end),'module_key':'ctf'})
    assert event.status_code == 201
    eid = event.json()['event_id']
    base = f'/events/{eid}'
    track = org.post(base+'/tracks',json={'title':'A'}).json()['track_id']
    task = org.post(base+'/tasks',json={'track_id':track,'title':'A','statement':'Тест', 'unlock_rule':'at_start',
        'checker_type':'exact_flag_v1','checker_version':'1','checker_config':{'expected_answer':'test-a'},
        'scoring_config':SCORING}).json()['task_id']
    assert org.post(base+'/publish').status_code == 200
    assert player.post(base+'/entries',json={'action':'individual'}).status_code == 201
    wait_for(lambda: player.access(task)=='open' or None,10,'відкриття завдання')
    key = str(uuid4())
    # Жодних змін дедлайну, годинника, черги або методів застосунку.
    with ThreadPoolExecutor(max_workers=1) as pool:
        with connect() as tx:
            tx.execute('LOCK TABLE user_sessions IN ACCESS EXCLUSIVE MODE')
            delayed = pool.submit(player.submit,task,'test-a',key)
            def blocked():
                return tx.execute('SELECT EXISTS (SELECT FROM pg_stat_activity '
                    'WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)))').fetchone()[0] or None
            wait_for(blocked,3,'очікування запиту на таблиці сесій',interval_s=.05)
            assert datetime.now(timezone.utc) < end
            def other_drained():
                return tx.execute("SELECT 1 FROM ingress_runs WHERE event_id=%s AND status='drained' LIMIT 1",
                                  (eid,)).fetchone()
            wait_for(other_drained,12,'drained на іншому API',interval_s=.1)
            assert datetime.now(timezone.utc) >= end and not delayed.done()
            assert tx.execute('SELECT count(*) FROM leaderboard_snapshots WHERE event_id=%s AND final',
                              (eid,)).fetchone()[0]==0
        receipt = accepted(delayed.result(timeout=5))
    assert start <= datetime.fromisoformat(receipt['received_at']) < end
    assert player.verdict(receipt)=='correct'
    rejected(player.submit(task,'test-a'),409,'event_closed')
    replay=player.submit(task,'test-a',key)
    assert replay.status_code==200 and replay.json()['id']==receipt['id']
    def final():
        page=player.get(base+'/leaderboard').json()
        return page if page.get('final') else None
    assert wait_for(final,15,'фінальний знімок')['rows'][0]['points']==120
