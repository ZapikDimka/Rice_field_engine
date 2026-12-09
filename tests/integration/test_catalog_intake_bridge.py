"""Приймання (частина 2) поверх справжніх портів каталогу: сесія, CSRF, доступ, еталон і журнал.

Застосунок приймання працює з тією самою БД, що й каталог; його таблиці створює власна міграція intake.
Перевірник і схвалення спроб (worker, scoring) тут не запускаються.
"""
import asyncio
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from competition_engine.catalog.auth import CSRF_COOKIE, SESSION_COOKIE
from competition_engine.catalog.db import connect
from competition_engine.catalog.intake_bridge import (
    AsyncAuditWriter, AsyncCatalogAccess, AsyncTaskConfigReader, CatalogSessionResolver,
)
from competition_engine.config import Settings
from competition_engine.contracts import models as intake
from competition_engine.intake.api import create_intake_app
from competition_engine.modules.ctf.checker import ExactFlagChecker
from tests.integration.catalog_support import entry_of, live_event, make_stand, requires_catalog

pytestmark = requires_catalog


def intake_settings() -> Settings:
    return Settings(
        DEPLOYMENT_PROFILE='integrated',
        DATABASE_URL=os.environ['DATABASE_URL'].replace('postgresql://', 'postgresql+asyncpg://', 1),
        FLAG_HMAC_KEY=os.environ['FLAG_HMAC_KEY'],
        FLAG_HMAC_KEY_VERSION=os.getenv('FLAG_HMAC_KEY_VERSION', '1'),
        INGRESS_ID='A',
    )


@pytest.fixture
def stand():
    return make_stand()


@pytest.fixture
def team(stand):
    """u2 і u3 в одній команді, u4 — в іншій. A відкрите, B після A, C пізніше."""
    return live_event(stand, members={'u2': 'Зелена', 'u3': 'Зелена', 'u4': 'Синя'})


@pytest.fixture
def intake_app(stand):
    app = create_intake_app(
        settings=intake_settings(),
        catalog_access=AsyncCatalogAccess(stand.catalog.catalog_access),
        task_config_reader=AsyncTaskConfigReader(),
        session_resolver=CatalogSessionResolver(stand.catalog.session_service),
        audit_writer=AsyncAuditWriter(),
    )
    with TestClient(app) as client:  # lifespan застосовує міграції intake
        yield client


def login(stand, intake_client: TestClient, label: str) -> dict[str, str]:
    """Вхід через каталог; приймання отримує ту саму cookie сесії. Повертає заголовок CSRF."""
    catalog_client = stand.client(label if label.startswith(stand.prefix) else stand.id(label))
    intake_client.cookies.clear()
    intake_client.cookies.set(SESSION_COOKIE, catalog_client.cookies[SESSION_COOKIE])
    return {'X-CSRF-Token': catalog_client.cookies[CSRF_COOKIE]}


def submit(client: TestClient, task_id: str, answer: str, headers: dict[str, str] | None = None):
    return client.post(f'/tasks/{task_id}/submissions', json={'answer': answer},
                       headers={'Idempotency-Key': uuid4().hex, **(headers or {})})


def stored(submission_id: str) -> tuple[str, str, dict]:
    with connect() as tx:
        return tx.execute('SELECT entry_id, author_id, prepared_answer FROM submissions WHERE submission_id=%s',
                          (submission_id,)).fetchone()


def test_submission_uses_catalog_session_entry_and_reference(stand, team, intake_app):
    csrf = login(stand, intake_app, 'u2')
    accepted = submit(intake_app, team.tasks['A'], '  flag-A\n', csrf)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()['status'] == 'pending'
    entry_id, author_id, prepared = stored(accepted.json()['id'])
    assert (entry_id, author_id) == (entry_of(team.event_id, stand.id('u2')), stand.id('u2'))

    config = asyncio.run(AsyncTaskConfigReader().get_config(team.tasks['A'], 1))
    answer = intake.PreparedCtfAnswer.model_validate(prepared)
    checker = ExactFlagChecker(settings=intake_settings())
    assert checker.check(answer, config) is True
    wrong = submit(intake_app, team.tasks['A'], 'FLAG-A', csrf)
    assert checker.check(intake.PreparedCtfAnswer.model_validate(stored(wrong.json()['id'])[2]), config) is False


def test_submission_requires_catalog_session_and_csrf(stand, team, intake_app):
    task = team.tasks['A']
    anonymous = submit(intake_app, task, 'flag-A', {'X-User-Id': stand.id('u2')})
    assert (anonymous.status_code, anonymous.json()['reason_code']) == (401, 'unauthenticated')
    catalog_client = stand.client(stand.id('u2'))
    intake_app.cookies.set(SESSION_COOKIE, catalog_client.cookies[SESSION_COOKIE])
    csrf = {'X-CSRF-Token': catalog_client.cookies[CSRF_COOKIE]}
    missing = submit(intake_app, task, 'flag-A')
    assert (missing.status_code, missing.json()['reason_code']) == (403, 'forbidden')
    forged = submit(intake_app, task, 'flag-A', {'X-CSRF-Token': 'forged'})
    assert (forged.status_code, forged.json()['reason_code']) == (403, 'forbidden')
    assert submit(intake_app, task, 'flag-A', csrf).status_code == 202
    assert catalog_client.delete('/sessions/current').status_code == 204  # вихід у каталозі
    revoked = submit(intake_app, task, 'flag-A', csrf)
    assert (revoked.status_code, revoked.json()['reason_code']) == (401, 'unauthenticated')


def test_catalog_unlock_rules_apply_to_submissions(stand, team, intake_app):
    csrf = login(stand, intake_app, 'u2')
    locked = submit(intake_app, team.tasks['B'], 'flag-B', csrf)
    assert (locked.status_code, locked.json()['reason_code']) == (409, 'task_locked')
    later = submit(intake_app, team.tasks['C'], 'flag-C', csrf)
    assert (later.status_code, later.json()['reason_code']) == (409, 'task_locked')
    stand.progress.mark_solved(team.event_id, entry_of(team.event_id, stand.id('u2')), team.tasks['A'])
    assert submit(intake_app, team.tasks['B'], 'flag-B', csrf).status_code == 202
    unknown = submit(intake_app, stand.id('missing-task'), 'x', csrf)
    assert (unknown.status_code, unknown.json()['reason_code']) == (404, 'not_found')
    outsider = stand.user('outsider')
    csrf = login(stand, intake_app, outsider)
    foreign = submit(intake_app, team.tasks['A'], 'flag-A', csrf)
    assert (foreign.status_code, foreign.json()['reason_code']) == (403, 'forbidden')


def test_teammate_sees_submission_other_team_does_not(stand, team, intake_app):
    csrf = login(stand, intake_app, 'u2')
    submission_id = submit(intake_app, team.tasks['A'], 'flag-A', csrf).json()['id']
    login(stand, intake_app, 'u3')
    seen = intake_app.get(f'/submissions/{submission_id}')  # читання без CSRF
    assert seen.status_code == 200 and seen.json()['author_id'] == stand.id('u2')
    login(stand, intake_app, 'u4')
    hidden = intake_app.get(f'/submissions/{submission_id}')
    assert (hidden.status_code, hidden.json()['reason_code']) == (403, 'forbidden')


def test_requeue_is_organizer_only_and_audited_in_catalog_journal(stand, team, intake_app):
    csrf = login(stand, intake_app, 'u2')
    submission_id = submit(intake_app, team.tasks['A'], 'flag-A', csrf).json()['id']
    with connect() as tx:
        tx.execute("UPDATE submissions SET status='processing_error', error_code='test' WHERE submission_id=%s",
                   (submission_id,))
    denied = intake_app.post(f'/submissions/{submission_id}/requeue', headers=csrf)
    assert (denied.status_code, denied.json()['reason_code']) == (403, 'forbidden')
    csrf = login(stand, intake_app, team.owner)
    request_id = 'req-' + uuid4().hex
    requeued = intake_app.post(f'/submissions/{submission_id}/requeue', headers={**csrf, 'X-Request-ID': request_id})
    assert requeued.status_code == 202, requeued.text
    assert requeued.json()['status'] == 'pending'
    assert ('attempt_requeued', team.owner, request_id) in stand.audit(team.event_id)
