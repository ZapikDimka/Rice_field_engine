from datetime import timedelta

from tests.integration.catalog_support import make_stand, now, requires_catalog
from tests.integration.test_catalog_api import FormDefaults

pytestmark = requires_catalog


def test_numeric_studio_roundtrips_tolerance_but_not_reference():
    stand = make_stand()
    owner = stand.user('numeric-owner','organizer')
    client = stand.client(owner)
    start = now()+timedelta(hours=1)
    eid = stand.event(owner,start=start,end=start+timedelta(hours=1))
    assert client.patch(f'/events/{eid}',json={'module_key':'numeric'}).status_code == 200
    stand.track(owner,eid)
    path = f'/ui/organizer/events/{eid}'
    fields = FormDefaults(client.get(path).text,'task-form').values
    assert fields['checker_type']=='numeric_v1' and fields['absolute_tolerance']=='0'
    fields.update(title='Тест чисел',expected_answer='31.852941',absolute_tolerance='0.002')
    response=client.post(path+'/tasks',data=fields)
    assert response.is_success and fields['expected_answer'] not in response.text
    tid=client.get(f'/events/{eid}/tasks').json()['items'][0]['task_id']
    edit=client.get(path,params={'edit_task':tid})
    values=FormDefaults(edit.text,'task-form').values
    assert values['absolute_tolerance']=='0.002' and values['expected_answer']==''
    assert fields['expected_answer'] not in edit.text
    # Необов’язкова порожня HTML-форма означає точне порівняння, а не число з коми чи float.
    assert client.post(path+'/tasks',data=values|{'expected_answer':'2','absolute_tolerance':''}).is_success
    assert stand.catalog.task_config_reader.get_config(tid,1).absolute_tolerance=='0'
