"""T11: справжні каталог, HTTP-приймання, worker, прогрес та фінальний знімок для другого модуля."""
import json
import os
from contextlib import ExitStack
from uuid import uuid4

import pytest

from tests.integrated.test_integrated_flow import BASE_URL, PASSWORD, accepted, rejected, wait_for
from tests.profile.numeric_demo import provision, session

pytestmark = pytest.mark.skipif(not (BASE_URL and PASSWORD), reason='потрібен інтегрований стенд з реальним gateway')


def test_t11_numeric_acceptance():
    with ExitStack() as stack:
        org, red, blue = (stack.enter_context(session(name,BASE_URL)) for name in ('org','u1','u2'))
        registry = org.get('/modules').json()['items']
        assert any(m['module_key']=='numeric' and 'numeric_v1' in m['checker_types'] for m in registry)
        eid, a, b, entries, _, end = provision(org,[red,blue],8,20)
        base = '/events/'+eid

        def access(player, task):
            res = player.get('/tasks/'+task)
            assert res.status_code == 200
            return res.json()['card']['access_status']

        def send(player, task, value, key=None):
            return player.post(f'/tasks/{task}/submissions', json={'answer':value},
                               headers={'Idempotency-Key':key or uuid4().hex})

        receipts = []
        def verdict(player, task, value, expected):
            receipt = accepted(send(player,task,value))
            receipts.append(receipt['id'])
            def checked():
                view = player.get(receipt['status_url'])
                assert view.status_code == 200
                status = view.json()['status']
                return status if status != 'pending' else None
            assert wait_for(checked,10,'результат numeric_v1',.1) == expected
            return receipt['id']

        wait_for(lambda: access(red,a)=='open' or None,15,'старт числової події')
        assert access(red,b) == 'locked'
        denied = send(red,b,'150')
        rejected(denied,409,'task_locked')
        public = red.get('/tasks/'+a)
        html = red.get('/ui/tasks/'+a)
        assert html.status_code == public.status_code == 200
        assert 'Подати число' in html.text and 'value="7.325"' not in html.text
        assert 'expected_value' not in public.text and 'checker_config_private' not in public.text
        rejected(send(red,a,'NaN'),422,'invalid_input')
        verdict(red,a,'7.33001','incorrect')   # за межею 0.005
        assert access(red,b)=='locked'
        winning = verdict(red,a,'7.330','correct')  # рівно на межі, число відрізняється від еталона
        assert access(red,b)=='open' and access(blue,b)=='locked'
        verdict(red,a,'7.325','already_solved')
        verdict(red,b,'1.5e2','correct')
        verdict(blue,a,'7.32','correct')        # інша включна межа, звичайна винагорода
        history = red.get(base+'/submissions/me').json()['items']
        assert winning in {row['id'] for row in history}
        assert all(not {'answer','prepared_answer','expected_value'}.intersection(row) for row in history)

        def scores(final):
            res = blue.get(base+'/leaderboard')
            if res.status_code==404:
                return None
            assert res.status_code==200
            page=res.json()
            values=[(r['entry_id'],r['points'],r['solves'],r['firsts'],r['rank']) for r in page['rows']]
            return page if page['final'] is final and values==[(entries[0],135,2,2,1),(entries[1],65,1,0,2)] else None

        live=wait_for(lambda:scores(False),10,'числовий рейтинг під час змагання')
        final=wait_for(lambda:scores(True),45,'фінал з тими самими балами')
        assert final['version']>live['version'] and blue.get(base).json()['state']=='finished'
        monitor=org.get(base+'/monitor').json()
        assert monitor['pending_count']==monitor['processing_error_count']==0
        rejected(send(blue,b,'150'),409,'event_closed')
        print('T11 '+json.dumps({'event_id':eid,'module':'numeric','checker':'numeric_v1','deadline':end.isoformat(),
              'receipts':len(receipts),'verdicts':['incorrect','correct','already_solved','correct','correct'],
              'progress_after_correct':'open','points':[r['points'] for r in final['rows']],
              'ranks':[r['rank'] for r in final['rows']],'final_version':final['version'],'final':final['final']},ensure_ascii=False))
