"""Порти каталогу для приймання без БД: перетворення моделей, помилки, CSRF і сумісність відбитків прапора."""
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from starlette.requests import Request

from competition_engine.catalog.auth import User
from competition_engine.catalog.intake_bridge import (
    AsyncCatalogAccess, AsyncTaskConfigReader, CatalogSessionResolver,
)
from competition_engine.contracts import models as intake
from competition_engine.contracts import types as catalog
from competition_engine.contracts.async_ports import CatalogAccessPort, TaskConfigReader
from competition_engine.contracts.enums import AccessStatus, AccountRole, ReasonCode
from competition_engine.contracts.errors import REASON_TO_HTTP_STATUS, CompetitionError, DomainError
from competition_engine.catalog.modules import build_module_registry
from competition_engine.modules.ctf.checker import ExactFlagChecker
from competition_engine.modules.ctf.module import DEFAULT_SCORING

UTC = timezone.utc
START = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


class FakeAccess:
    def __init__(self, result=None, exc: Exception | None = None):
        self.result, self.exc, self.calls = result, exc, []

    def resolve_access(self, task_id, author_id, received_at):
        self.calls.append((task_id, author_id, received_at))
        if self.exc:
            raise self.exc
        return self.result


class FakeConfigs:
    def __init__(self, config):
        self.config = config

    def get_config(self, task_id, config_version):
        return self.config


class FakeSessions:
    def __init__(self):
        self.csrf_checked: list[str | None] = []

    def resolve_user(self, token):
        if token != 'good-token':
            raise DomainError(catalog.ReasonCode.UNAUTHENTICATED, 'Потрібен вхід.')
        return User('u2', 'u2', 'Гравець', catalog.AccountRole.PARTICIPANT, 'Europe/Kyiv', 'sess-1')

    def verify_csrf(self, user, csrf_token):
        self.csrf_checked.append(csrf_token)
        if csrf_token != 'good-csrf':
            raise DomainError(catalog.ReasonCode.FORBIDDEN, 'Недійсний CSRF-токен.')


def catalog_context() -> catalog.TaskAccessContext:
    return catalog.TaskAccessContext(
        event_id='E1', task_id='T1', entry_id='N1', author_id='u2', start_at=START,
        end_at=START + timedelta(hours=3), access_status=catalog.AccessStatus.OPEN, module_key='ctf',
        checker_type='exact_flag_v1', checker_version='1', config_version=2)


def catalog_config(checker: ExactFlagChecker, flag: str) -> catalog.CtfTaskConfig:
    key_version, digest = checker.reference_digest(flag)
    return catalog.CtfTaskConfig(
        task_id='T1', module_key='ctf', module_version='1', checker_type='exact_flag_v1', checker_version='1',
        config_version=2, reference_digest=digest, key_version=key_version, scoring_config=DEFAULT_SCORING)


def request(method: str, cookies: str | None = None, csrf: str | None = None) -> Request:
    headers = []
    if cookies:
        headers.append((b'cookie', cookies.encode()))
    if csrf:
        headers.append((b'x-csrf-token', csrf.encode()))
    return Request({'type': 'http', 'method': method, 'path': '/tasks/T1/submissions', 'headers': headers,
                    'query_string': b''})


async def test_access_returns_intake_model_with_same_fields():
    service = FakeAccess(catalog_context())
    port = AsyncCatalogAccess(service)
    assert isinstance(port, CatalogAccessPort)
    received = START + timedelta(minutes=5)
    context = await port.resolve_access('T1', 'u2', received)
    assert type(context) is intake.TaskAccessContext
    assert context.access_status is AccessStatus.OPEN and context.config_version == 2
    assert context.start_at == START and context.end_at == START + timedelta(hours=3)
    assert context.model_dump(mode='json') == catalog_context().model_dump(mode='json')
    assert service.calls == [('T1', 'u2', received)]


@pytest.mark.parametrize('code', list(catalog.ReasonCode))
async def test_domain_error_becomes_competition_error_with_same_status(code):
    port = AsyncCatalogAccess(FakeAccess(exc=DomainError(code, 'повідомлення')))
    with pytest.raises(CompetitionError) as caught:
        await port.resolve_access('T1', 'u2', START)
    assert caught.value.reason_code is ReasonCode(code.value)
    assert caught.value.message == 'повідомлення'
    assert caught.value.status_code == REASON_TO_HTTP_STATUS[code.value] != 500


async def test_unreachable_catalog_database_is_service_unavailable():
    port = AsyncCatalogAccess(FakeAccess(exc=psycopg.OperationalError('connection refused')))
    with pytest.raises(CompetitionError) as caught:
        await port.resolve_access('T1', 'u2', START)
    assert caught.value.reason_code is ReasonCode.SERVICE_UNAVAILABLE and caught.value.status_code == 503


async def test_programming_errors_are_not_masked_as_unavailable():
    port = AsyncCatalogAccess(FakeAccess(exc=KeyError('bug')))
    with pytest.raises(KeyError):
        await port.resolve_access('T1', 'u2', START)


async def test_config_reader_output_is_accepted_by_the_intake_checker():
    """Еталон каталогу і відповідь, підготовлена прийманням, мають збігатися за того самого ключа і версії."""
    catalog_checker = ExactFlagChecker({'1': b'shared-flag-key'}, '1')
    port = AsyncTaskConfigReader(FakeConfigs(catalog_config(catalog_checker, 'flag{ok}')))
    assert isinstance(port, TaskConfigReader)
    config = await port.get_config('T1', 2)
    assert type(config) is intake.CtfTaskConfig and config.key_version == '1' and config.checker_version == '1'

    intake_checker = ExactFlagChecker(hmac_key='shared-flag-key', default_key_version='1')
    right = intake_checker.prepare_answer('  flag{ok}\n', config)
    wrong = intake_checker.prepare_answer('FLAG{ok}', config)
    assert type(right) is intake.PreparedCtfAnswer and right.checker_version == '1'
    assert intake_checker.check(right, config) is True
    assert intake_checker.check(wrong, config) is False


async def test_numeric_bridge_preserves_pins_and_dispatches_both_intake_operations():
    registry = build_module_registry()
    module = registry.get_module('numeric', '1')
    stored = module.build_task_config('TN', 7, 'numeric_v1', '1',
                                      catalog.CheckerInput(expected_answer='-2.50', absolute_tolerance='1e-2'),
                                      DEFAULT_SCORING)
    config = await AsyncTaskConfigReader(FakeConfigs(stored)).get_config('TN', 7)
    assert isinstance(config, intake.NumericTaskConfig)
    assert config.model_dump() == stored.model_dump()
    assert config.config_version == 7 and config.expected_value == '-2.5' and config.absolute_tolerance == '0.01'
    checker = registry.for_intake_config(config)
    assert checker is module
    answer = checker.prepare_answer('-2.510', config)
    assert type(answer) is intake.PreparedNumericAnswer and answer.value == '-2.51'
    assert checker.check(answer, config)
    assert not checker.check(checker.prepare_answer('-2.511', config), config)
    for invalid in ({'module_version': '2'}, {'checker_version': '2'}, {'module_version': '1.0.0'}, {'module_key': 'ctf'}):
        with pytest.raises(CompetitionError) as caught:
            registry.for_intake_config(config.model_copy(update=invalid))
        assert caught.value.status_code == 422


async def test_checker_refuses_when_key_versions_differ():
    """Каталог типово пише key_version «1», приймання типово «v1»: integrated має задати FLAG_HMAC_KEY_VERSION явно."""
    config = await AsyncTaskConfigReader(FakeConfigs(
        catalog_config(ExactFlagChecker({'1': b'shared-flag-key'}, '1'), 'flag{ok}'))).get_config('T1', 2)
    with pytest.raises(RuntimeError):
        ExactFlagChecker(hmac_key='shared-flag-key', default_key_version='v1').prepare_answer('flag{ok}', config)


async def test_session_from_catalog_cookie_on_read_without_csrf():
    sessions = FakeSessions()
    view = await CatalogSessionResolver(sessions).resolve_session(request('GET', 'competition_session=good-token'))
    assert type(view) is intake.SessionView
    assert (view.user_id, view.role, view.timezone) == ('u2', AccountRole.PARTICIPANT, 'Europe/Kyiv')
    assert sessions.csrf_checked == []


async def test_submission_requires_csrf_token():
    sessions = FakeSessions()
    resolver = CatalogSessionResolver(sessions)
    with pytest.raises(CompetitionError) as caught:
        await resolver.resolve_session(request('POST', 'competition_session=good-token'))
    assert caught.value.reason_code is ReasonCode.FORBIDDEN
    with pytest.raises(CompetitionError):
        await resolver.resolve_session(request('POST', 'competition_session=good-token', csrf='forged'))
    view = await resolver.resolve_session(request('POST', 'competition_session=good-token', csrf='good-csrf'))
    assert view.user_id == 'u2'
    assert sessions.csrf_checked == [None, 'forged', 'good-csrf']


@pytest.mark.parametrize('cookies', [None, 'competition_session=stolen', 'competition_session='])
async def test_missing_or_unknown_session_is_unauthenticated(cookies):
    with pytest.raises(CompetitionError) as caught:
        await CatalogSessionResolver(FakeSessions()).resolve_session(request('GET', cookies))
    assert caught.value.reason_code is ReasonCode.UNAUTHENTICATED and caught.value.status_code == 401


async def test_user_id_header_is_ignored():
    """Заголовок X-User-Id тестового резолвера більше не дає доступу."""
    spoofed = Request({'type': 'http', 'method': 'GET', 'path': '/', 'query_string': b'',
                       'headers': [(b'x-user-id', b'u2'), (b'x-user-role', b'organizer')]})
    with pytest.raises(CompetitionError) as caught:
        await CatalogSessionResolver(FakeSessions()).resolve_session(spoofed)
    assert caught.value.reason_code is ReasonCode.UNAUTHENTICATED
