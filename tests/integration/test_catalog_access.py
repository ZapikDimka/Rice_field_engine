"""T02–T04 і файли: правила відкриття, прямий доступ, цикли, команда, межі часу, приватне сховище."""
import io
from datetime import timedelta

import httpx
import pytest

from competition_engine.catalog.files import AttachmentService, S3ObjectStore
from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.types import AccessStatus, ReasonCode
from tests.integration.catalog_support import requires_catalog, entry_of, live_event, make_stand, now, validate

pytestmark = requires_catalog


@pytest.fixture
def stand():
    return make_stand()


class Upload:
    def __init__(self, name, data, media_type='text/plain'):
        self.filename, self.content_type, self.file = name, media_type, io.BytesIO(data)


def statuses(client, event_id):
    body = client.get(f'/events/{event_id}/tasks').json()
    validate('TaskCards', body)
    return {card['title']: card['access_status'] for card in body['items']}


def test_t02_three_unlock_modes_and_locked_detail_hides_content(stand):
    live = live_event(stand, members={'u2': 'Зелена'})
    player = stand.client(stand.id('u2'))
    assert statuses(player, live.event_id) == {'A': 'open', 'B': 'locked', 'C': 'locked'}
    locked = player.get(f"/tasks/{live.tasks['B']}")
    assert locked.status_code == 200
    validate('TaskDetail', locked.json())
    assert 'statement' not in locked.json() and 'attachments' not in locked.json()
    assert locked.json()['card']['prerequisite_task_id'] == live.tasks['A']
    detail = player.get(f"/tasks/{live.tasks['A']}").json()
    validate('TaskDetail', detail)
    assert detail['statement'] == 'Умова A' and detail['attachments'] == [] and detail['is_solved'] is False
    stand.progress.mark_solved(live.event_id, entry_of(live.event_id, stand.id('u2')), live.tasks['A'])
    assert statuses(player, live.event_id) == {'A': 'open', 'B': 'open', 'C': 'locked'}
    assert player.get(f"/tasks/{live.tasks['A']}").json()['is_solved'] is True
    outsider = stand.client(stand.user('outsider'))
    assert outsider.get(f'/events/{live.event_id}/tasks').json()['reason_code'] == 'forbidden'
    assert outsider.get(f"/tasks/{live.tasks['A']}").status_code == 403
    assert stand.client(live.owner).get(f'/events/{live.event_id}/tasks').status_code == 200


def test_t02_files_need_open_task_and_signed_url(stand):
    owner = stand.user('org', 'organizer')
    start, end = now() - timedelta(hours=1), now() + timedelta(days=1)
    event = stand.event(owner, start=start, end=end)
    track = stand.track(owner, event)
    a = stand.task(owner, event, track, 'A')
    c = stand.task(owner, event, track, 'C', rule='at_time', opens_at=now() + timedelta(hours=1))
    org = stand.client(owner)
    payload = b'training material\n'
    uploaded = org.post(f'/tasks/{a}/attachments', files={'file': ('../demo-log.txt', payload, 'text/plain')})
    assert uploaded.status_code == 201
    validate('AttachmentView', uploaded.json())
    assert uploaded.json()['file_name'] == 'demo-log.txt' and uploaded.json()['size_bytes'] == len(payload)
    hidden = org.post(f'/tasks/{c}/attachments', files={'file': ('c.zip', b'PK', 'application/zip')}).json()
    stand.catalog.event_service.publish_event(event, owner, at=start - timedelta(minutes=5))
    assert org.post(f'/tasks/{a}/attachments', files={'file': ('late.txt', b'x')}).status_code == 409
    player_id = stand.user('p')
    stand.join(event, player_id, at=start - timedelta(minutes=1))
    player = stand.client(player_id)

    link = player.post(f"/tasks/{a}/attachments/{uploaded.json()['attachment_id']}/link")
    assert link.status_code == 200
    validate('AttachmentLink', link.json())
    download = httpx.get(link.json()['download_url'])
    assert download.status_code == 200 and download.content == payload
    assert 'attachment' in download.headers['content-disposition']
    # Об’єкт приватний: без підпису або з підробленим підписом — відмова сховища.
    bare = link.json()['download_url'].split('?')[0]
    assert httpx.get(bare).status_code == 403
    assert httpx.get(link.json()['download_url'].replace('X-Amz-Signature=', 'X-Amz-Signature=0')).status_code == 403

    denied = player.post(f"/tasks/{c}/attachments/{hidden['attachment_id']}/link")
    assert denied.status_code == 409 and denied.json()['reason_code'] == 'task_locked'
    assert player.post(f"/tasks/{a}/attachments/{hidden['attachment_id']}/link").status_code == 404
    assert stand.client(stand.user('x')).post(
        f"/tasks/{a}/attachments/{uploaded.json()['attachment_id']}/link").status_code == 403
    with_body = player.post(f"/tasks/{a}/attachments/{uploaded.json()['attachment_id']}/link",
                            headers={'X-CSRF-Token': 'forged'})
    assert with_body.status_code == 403


def test_t02_prerequisite_cycle_and_window_block_publication(stand):
    owner = stand.user('org', 'organizer')
    start, end = now() + timedelta(days=1), now() + timedelta(days=2)
    event = stand.event(owner, start=start, end=end)
    track = stand.track(owner, event)
    a = stand.task(owner, event, track, 'A')
    b = stand.task(owner, event, track, 'B', rule='after_solve', prerequisite=a)
    stand.task(owner, event, track, 'A', rule='after_solve', prerequisite=b, task_id=a)  # тепер A ↔ B
    org = stand.client(owner)
    blocked = org.post(f'/events/{event}/publish')
    assert blocked.status_code == 422 and blocked.json()['reason_code'] == 'invalid_prerequisite'
    assert 'A → B → A' in blocked.json()['message'] or 'B → A → B' in blocked.json()['message']
    self_ref = org.put(f'/tasks/{a}', json={
        'track_id': track, 'title': 'A', 'statement': '', 'checker_type': 'exact_flag_v1', 'checker_version': '1',
        'checker_config': {'expected_answer': 'f'}, 'unlock_rule': 'after_solve', 'prerequisite_task_id': a,
        'scoring_config': {'first_points': 120, 'base_points': 100, 'decay': 1, 'floor': 1}})
    assert self_ref.json()['reason_code'] == 'invalid_prerequisite'
    stand.task(owner, event, track, 'A', task_id=a)
    stand.task(owner, event, track, 'C', rule='at_time', opens_at=end + timedelta(minutes=1))
    outside = org.post(f'/events/{event}/publish')
    assert outside.status_code == 422 and 'поза вікном' in outside.json()['message']
    assert stand.catalog.event_service.get_event(event, owner).state == 'draft'


def test_t03_team_shares_progress_and_individuals_do_not(stand):
    live = live_event(stand, members={'u2': 'Зелена', 'u3': 'Зелена', 'u4': 'Жовта'})
    team = entry_of(live.event_id, stand.id('u2'))
    assert entry_of(live.event_id, stand.id('u3')) == team != entry_of(live.event_id, stand.id('u4'))
    stand.progress.mark_solved(live.event_id, team, live.tasks['A'])
    for label, expected in (('u2', 'open'), ('u3', 'open'), ('u4', 'locked')):
        assert statuses(stand.client(stand.id(label)), live.event_id)['B'] == expected, label

    owner = stand.user('org2', 'organizer')
    start = now() - timedelta(hours=1)
    solo = stand.event(owner, start=start, end=now() + timedelta(days=1), mode='individual')
    track = stand.track(owner, solo)
    first = stand.task(owner, solo, track, 'A')
    stand.task(owner, solo, track, 'B', rule='after_solve', prerequisite=first)
    stand.catalog.event_service.publish_event(solo, owner, at=start - timedelta(minutes=5))
    p1, p2 = stand.user('s1'), stand.user('s2')
    for user in (p1, p2):
        stand.join(solo, user, 'individual', at=start - timedelta(minutes=1))
    assert entry_of(solo, p1) != entry_of(solo, p2)
    stand.progress.mark_solved(solo, entry_of(solo, p1), first)
    assert statuses(stand.client(p1), solo)['B'] == 'open'
    assert statuses(stand.client(p2), solo)['B'] == 'locked'


def test_resolve_access_matches_boundary_contract(stand):
    import json
    from tests.integration.catalog_support import ROOT
    example = json.loads((ROOT / 'examples/Boundary_Examples.json').read_text(encoding='utf-8'))['context']
    live = live_event(stand, members={'u2': 'Зелена'})
    author = stand.id('u2')
    context = stand.catalog.catalog_access.resolve_access(live.tasks['A'], author, now())
    payload = context.model_dump(mode='json')
    validate('TaskAccessContext', payload)
    same = {k: v for k, v in example.items() if k not in ('event_id', 'task_id', 'entry_id', 'author_id',
                                                           'start_at', 'end_at')}
    assert {k: payload[k] for k in same} == same
    assert (payload['task_id'], payload['author_id']) == (live.tasks['A'], author)
    assert stand.catalog.catalog_access.resolve_access(live.tasks['B'], author, now()).access_status == 'locked'
    before = stand.catalog.catalog_access.resolve_access(live.tasks['A'], author, live.start - timedelta(milliseconds=1))
    assert before.access_status == AccessStatus.LOCKED
    for task, user, code in ((live.tasks['A'], stand.user('nobody'), ReasonCode.FORBIDDEN),
                             ('missing-' + stand.prefix, author, ReasonCode.NOT_FOUND)):
        with pytest.raises(DomainError) as err:
            stand.catalog.catalog_access.resolve_access(task, user, now())
        assert err.value.reason_code == code
    config = stand.catalog.task_config_reader.get_config(live.tasks['A'], context.config_version)
    assert config.checker_type == context.checker_type and 'flag-A' not in config.model_dump_json()


def test_t04_registration_link_and_access_boundaries(stand, monkeypatch):
    owner = stand.user('org', 'organizer')
    start, end = now() + timedelta(hours=1), now() + timedelta(hours=3)
    event = stand.event(owner, start=start, end=end, zone='Europe/Kyiv')
    track = stand.track(owner, event)
    a = stand.task(owner, event, track, 'A')
    files = stand.catalog.attachment_service
    attachment = files.store_attachment(a, owner, Upload('f.txt', b'data')).attachment_id
    stand.catalog.event_service.publish_event(event, owner)
    early, late = stand.user('early'), stand.user('late')
    stand.join(event, early, at=start - timedelta(microseconds=1))
    with pytest.raises(DomainError) as closed:
        stand.join(event, late, at=start)
    assert closed.value.reason_code == ReasonCode.REGISTRATION_CLOSED
    with pytest.raises(DomainError) as leave:
        stand.catalog.entry_service.leave_entry(event, early, at=start)
    assert leave.value.reason_code == ReasonCode.REGISTRATION_CLOSED

    def link_error(at):
        with pytest.raises(DomainError) as err:
            files.issue_link(a, attachment, early, at)
        return err.value.reason_code

    assert link_error(start - timedelta(milliseconds=1)) == ReasonCode.EVENT_NOT_OPEN
    assert link_error(end) == ReasonCode.EVENT_CLOSED
    assert link_error(end - timedelta(microseconds=200_000)) == ReasonCode.EVENT_CLOSED
    assert files.issue_link(a, attachment, early, end - timedelta(seconds=1)).expires_at == end
    assert files.issue_link(a, attachment, early, start).expires_at == start + timedelta(seconds=300)
    capped = files.issue_link(a, attachment, early, end - timedelta(seconds=10))
    assert capped.expires_at == end  # не довше за вікно доступу
    assert files.issue_link(a, attachment, owner, end + timedelta(days=1)).expires_at > end  # власник
    # Контроль доступу завершився через 4 с після приймання запиту.
    # Це скорочує TTL підпису, але не закриває завдання раніше за дедлайн.
    from competition_engine.catalog import files as file_module
    signed_at = end - timedelta(seconds=6)
    class SigningClock(file_module.datetime):
        @classmethod
        def now(cls, tz):
            return signed_at.astimezone(tz)
    monkeypatch.setattr(file_module, 'datetime', SigningClock)
    delayed = files.issue_link(a, attachment, early, end - timedelta(seconds=10))
    from urllib.parse import parse_qs, urlsplit
    assert parse_qs(urlsplit(delayed.download_url).query)['X-Amz-Expires'] == ['6']
    assert delayed.expires_at == end


def test_t04_same_start_shown_in_each_viewer_zone(stand):
    from datetime import datetime, timezone
    owner = stand.user('org', 'organizer')
    start = datetime(2027, 12, 1, 18, 0, tzinfo=timezone.utc)
    event = stand.event(owner, start=start, end=start + timedelta(days=1), zone='Europe/Kyiv')
    stand.catalog.event_service.publish_event(event, owner)
    for zone, local in (('Europe/Kyiv', '01.12.2027 20:00 EET'), ('America/New_York', '01.12.2027 13:00 EST'),
                        ('Asia/Tokyo', '02.12.2027 03:00 JST')):
        client = stand.client(stand.user('z' + zone.split('/')[1], zone=zone))
        page = client.get('/ui').text
        assert local in page and '01.12.2027 18:00:00 UTC' in page, zone


def test_quota_and_failed_storage_do_not_publish_broken_files(stand):
    owner = stand.user('org', 'organizer')
    event = stand.event(owner, start=now() + timedelta(days=1), end=now() + timedelta(days=2))
    task = stand.task(owner, event, stand.track(owner, event), 'A')
    small = AttachmentService(S3ObjectStore(), stand.progress, stand.catalog.audit_writer, max_bytes=8)
    with pytest.raises(DomainError) as quota:
        small.store_attachment(task, owner, Upload('big.bin', b'123456789'))
    assert quota.value.reason_code == ReasonCode.QUOTA_EXCEEDED

    class BrokenStore(S3ObjectStore):
        def put(self, *args, **kwargs):
            raise OSError('сховище недоступне')

    broken = AttachmentService(BrokenStore(), stand.progress, stand.catalog.audit_writer)
    with pytest.raises(DomainError) as down:
        broken.store_attachment(task, owner, Upload('x.txt', b'x'))
    assert down.value.reason_code == ReasonCode.SERVICE_UNAVAILABLE
    states = [s.value for _, s in stand.catalog.attachment_service.list_attachments(task, owner)]
    assert states == ['failed']
    stand.catalog.event_service.publish_event(event, owner)  # failed не блокує й не видно учасникам
