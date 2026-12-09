from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from competition_engine.contracts.enums import (
    AccessStatus,
    AuditAction,
    ReasonCode,
    UnlockRule,
)
from competition_engine.contracts.errors import CompetitionError
from competition_engine.contracts.models import (
    ApplyResult,
    CheckedSubmission,
    CtfTaskConfig,
    NumericTaskConfig,
    ScoringConfig,
    SolvedTaskSet,
    StoredTaskConfig,
    TaskAccessContext,
    ensure_utc,
)
from competition_engine.contracts.async_transaction import Transaction


def compute_ctf_digest(raw_flag: str, hmac_key: str) -> str:
    normalized = raw_flag.strip().encode("utf-8")
    return hmac.new(hmac_key.encode("utf-8"), normalized, hashlib.sha256).hexdigest()


def build_default_contract_fixture() -> dict[str, Any]:
    """
    Контрольний набір із розділів 16 та 18 ТЗ (E1, команди G1/G2/G3,
    завдання A/B, відкриття at_start, after_solve, at_time).
    """
    return {
        "event": {
            "event_id": "E1",
            "module_key": "ctf",
            "module_version": "1.0.0",
            "config_version": 1,
            "start_at": "2026-12-01T18:00:00Z",
            "end_at": "2026-12-01T20:00:00Z",
            "state": "live",
        },
        "events": [
            {"event_id": "EN", "module_key": "numeric", "module_version": "1", "config_version": 1,
             "start_at": "2026-12-01T18:00:00Z", "end_at": "2030-01-01T00:00:00Z", "state": "live"},
        ],
        "members": [
            {"event_id": "E1", "user_id": "U1", "entry_id": "G1"},
            {"event_id": "E1", "user_id": "U2", "entry_id": "G2"},
            {"event_id": "E1", "user_id": "U3", "entry_id": "G2"},
            {"event_id": "E1", "user_id": "U4", "entry_id": "G3"},
            {"event_id": "EN", "user_id": "U1", "entry_id": "GN"},
        ],
        "tasks": [
            {
                "task_id": "T1",
                "event_id": "E1",
                "unlock_rule": "at_start",
                "opens_at": None,
                "prerequisite_task_id": None,
                "checker_type": "exact_flag_v1",
                "checker_version": "1.0.0",
                "config_version": 1,
                "demo_answer": "CTF{reverse_alpha_1}",
                "scoring_config": {
                    "first_points": 120,
                    "base_points": 100,
                    "decay": 1,
                    "floor": 1,
                },
            },
            {
                "task_id": "T2",
                "event_id": "E1",
                "unlock_rule": "after_solve",
                "opens_at": None,
                "prerequisite_task_id": "T1",
                "checker_type": "exact_flag_v1",
                "checker_version": "1.0.0",
                "config_version": 1,
                "demo_answer": "CTF{reverse_beta_2}",
                "scoring_config": {
                    "first_points": 120,
                    "base_points": 100,
                    "decay": 1,
                    "floor": 1,
                },
            },
            {
                "task_id": "T3",
                "event_id": "E1",
                "unlock_rule": "at_time",
                "opens_at": "2026-12-01T19:00:00Z",
                "prerequisite_task_id": None,
                "checker_type": "exact_flag_v1",
                "checker_version": "1.0.0",
                "config_version": 1,
                "demo_answer": "CTF{forensics_gamma_3}",
                "scoring_config": {
                    "first_points": 120,
                    "base_points": 100,
                    "decay": 1,
                    "floor": 1,
                },
            },
            {"task_id": "TN", "event_id": "EN", "checker_type": "numeric_v1", "checker_version": "1",
             "module_version": "1", "config_version": 1, "expected_value": "-2.5", "absolute_tolerance": "0.01"},
        ],
        "solved_tasks": {},
    }


def load_fixture_data(path: str | Path | None = None) -> dict[str, Any]:
    # Формат intake (T1, U1) не збігається з форматом офіційних examples/ (A, u1).
    # Набір автономного API та worker не повинен залежати від робочого каталогу.
    if path is None:
        return build_default_contract_fixture()
    return json.loads(Path(path).read_text(encoding="utf-8"))


class FixtureProgressReader:
    """Тестовий прогрес для перевірки залежних завдань (after_solve)."""

    def __init__(self, initial_solved: dict[tuple[str, str], set[str]] | None = None) -> None:
        self._solved: dict[tuple[str, str], set[str]] = initial_solved or {}

    def mark_solved(self, event_id: str, entry_id: str, task_id: str) -> None:
        self._solved.setdefault((event_id, entry_id), set()).add(task_id)

    async def get_solved_tasks(self, event_id: str, entry_id: str) -> SolvedTaskSet:
        tasks = sorted(self._solved.get((event_id, entry_id), set()))
        return SolvedTaskSet(
            event_id=event_id,
            entry_id=entry_id,
            solved_tasks=tasks,
        )


class FixtureCatalogAccess:
    """
    Тестовий адаптер CatalogAccessPort для модуля приймання.
    Використовує event, members, tasks та поточний прогрес розв'язань.
    """

    def __init__(
        self,
        fixture: dict[str, Any] | None = None,
        progress_reader: FixtureProgressReader | None = None,
    ) -> None:
        data = fixture if fixture is not None else load_fixture_data()
        self.events: dict[str, dict[str, Any]] = {}
        if "event" in data and isinstance(data["event"], dict):
            ev = data["event"]
            self.events[ev["event_id"]] = ev
        for ev in data.get("events", []):
            self.events[ev["event_id"]] = ev

        self.members: dict[tuple[str, str], str] = {}
        for m in data.get("members", []):
            self.members[(m["event_id"], m["user_id"])] = m["entry_id"]

        self.tasks: dict[str, dict[str, Any]] = {}
        for t in data.get("tasks", []):
            self.tasks[t["task_id"]] = t

        self.progress_reader = progress_reader or FixtureProgressReader()

    async def resolve_event_entry(self, event_id: str, author_id: str) -> str:
        if event_id not in self.events:
            raise CompetitionError(ReasonCode.NOT_FOUND, 'Подію не знайдено.')
        entry_id = self.members.get((event_id, author_id))
        if entry_id is None:
            raise CompetitionError(ReasonCode.FORBIDDEN, 'Автор не зареєстрований у цій події.')
        return entry_id

    async def resolve_access(
        self,
        task_id: str,
        author_id: str,
        received_at: datetime,
    ) -> TaskAccessContext:
        ts = ensure_utc(received_at)
        task = self.tasks.get(task_id)
        if task is None:
            raise CompetitionError(ReasonCode.NOT_FOUND, f"Task '{task_id}' not found")

        event_id = task["event_id"]
        entry_id = await self.resolve_event_entry(event_id, author_id)
        event = self.events[event_id]

        start_at = ensure_utc(datetime.fromisoformat(event["start_at"].replace("Z", "+00:00")))
        end_at = ensure_utc(datetime.fromisoformat(event["end_at"].replace("Z", "+00:00")))

        unlock_rule = UnlockRule(task.get("unlock_rule") or task.get("unlock", "at_start"))
        access_status = AccessStatus.OPEN

        if unlock_rule == UnlockRule.AT_TIME:
            opens_raw = task.get("opens_at")
            if opens_raw is not None:
                opens_at = ensure_utc(datetime.fromisoformat(opens_raw.replace("Z", "+00:00")))
                if ts < opens_at:
                    access_status = AccessStatus.LOCKED
        elif unlock_rule == UnlockRule.AFTER_SOLVE:
            prereq = task.get("prerequisite_task_id") or task.get("prerequisite")
            if prereq:
                solved_set = await self.progress_reader.get_solved_tasks(event_id, entry_id)
                if prereq not in solved_set.solved_tasks:
                    access_status = AccessStatus.LOCKED

        return TaskAccessContext(
            event_id=event_id,
            task_id=task_id,
            entry_id=entry_id,
            author_id=author_id,
            start_at=start_at,
            end_at=end_at,
            access_status=access_status,
            module_key=event.get("module_key", "ctf"),
            checker_type=task.get("checker_type", "exact_flag_v1"),
            checker_version=task.get("checker_version", "1" if task.get("checker_type") == "numeric_v1" else "1.0.0"),
            config_version=int(task.get("config_version", 1)),
        )


class FixtureTaskConfigReader:
    """Читає закріплені конфігурації автономного intake; для демопрапорів обчислює HMAC."""

    def __init__(
        self,
        fixture: dict[str, Any] | None = None,
        hmac_key: str = "dev-flag-hmac-secret-key-change-me",
        key_version: str = "v1",
    ) -> None:
        data = fixture if fixture is not None else load_fixture_data()
        self.hmac_key = hmac_key
        self.key_version = key_version
        self._configs: dict[tuple[str, int], StoredTaskConfig] = {}

        for t in data.get("tasks", []):
            task_id = t["task_id"]
            cfg_ver = int(t.get("config_version", 1))
            scoring_raw = t.get(
                "scoring_config",
                {"first_points": 120, "base_points": 100, "decay": 1, "floor": 1},
            )
            scoring = ScoringConfig.model_validate(scoring_raw)

            checker_type = t.get("checker_type", "exact_flag_v1")
            if checker_type == "numeric_v1":
                self._configs[(task_id, cfg_ver)] = NumericTaskConfig(
                    task_id=task_id, module_version=t.get("module_version", "1"),
                    checker_version=t.get("checker_version", "1"), config_version=cfg_ver,
                    expected_value=t["expected_value"], absolute_tolerance=t.get("absolute_tolerance", "0"),
                    scoring_config=scoring)
                continue
            if checker_type != "exact_flag_v1":
                raise ValueError(f"Невідомий тип перевірки завдання {task_id}")

            if "reference_digest" in t:
                ref_digest = t["reference_digest"]
            else:
                demo_answer = t.get("demo_answer") or t.get("expected_answer", "")
                ref_digest = compute_ctf_digest(demo_answer, self.hmac_key)

            self._configs[(task_id, cfg_ver)] = CtfTaskConfig(
                task_id=task_id,
                module_key="ctf",
                module_version=t.get("module_version", "1.0.0"),
                checker_type="exact_flag_v1",
                checker_version=t.get("checker_version", "1.0.0"),
                config_version=cfg_ver,
                reference_digest=ref_digest,
                key_version=t.get("key_version", self.key_version),
                scoring_config=scoring,
            )

    async def get_config(self, task_id: str, config_version: int) -> StoredTaskConfig:
        cfg = self._configs.get((task_id, config_version))
        if cfg is None:
            raise CompetitionError(
                ReasonCode.NOT_FOUND,
                f"Config not found for task '{task_id}' version {config_version}",
            )
        return cfg


class RecordingFactSink:
    """
    Тестовий приймач CheckedFactSink для перевірки полів і порядку виданих фактів.
    Імітує дедуплікацію (task_id, entry_id) та оновлення прогресу для розблокування рівнів.
    """

    def __init__(self, progress_reader: FixtureProgressReader | None = None) -> None:
        self.facts: list[CheckedSubmission] = []
        self._solves_by_task: dict[str, set[str]] = {}
        self._winner_by_task: dict[str, tuple[tuple[datetime, str, str], str]] = {}
        self.progress_reader = progress_reader

    async def apply_checked(self, fact: CheckedSubmission, tx: Transaction) -> ApplyResult:
        self.facts.append(fact)

        if not fact.correct:
            unique_count = len(self._solves_by_task.get(fact.task_id, set()))
            return ApplyResult(
                new_solve=False,
                winner_changed=False,
                unique_solves=unique_count,
            )

        task_solvers = self._solves_by_task.setdefault(fact.task_id, set())
        is_new_solve = fact.entry_id not in task_solvers
        task_solvers.add(fact.entry_id)

        if is_new_solve and self.progress_reader is not None:
            self.progress_reader.mark_solved(fact.event_id, fact.entry_id, fact.task_id)

        earliest_key = (ensure_utc(fact.received_at), fact.ingress_id, fact.submission_id)
        current_winner = self._winner_by_task.get(fact.task_id)
        winner_changed = False

        if current_winner is None or earliest_key < current_winner[0]:
            prev_entry = current_winner[1] if current_winner is not None else None
            self._winner_by_task[fact.task_id] = (earliest_key, fact.entry_id)
            winner_changed = prev_entry != fact.entry_id

        return ApplyResult(
            new_solve=is_new_solve,
            winner_changed=winner_changed,
            unique_solves=len(task_solvers),
        )

    def export_checked_facts_json(self) -> str:
        payload = [fact.model_dump(mode="json") for fact in self.facts]
        return json.dumps(payload, indent=2)


class InMemoryAuditWriter:
    """Тестовий журнал аудиту."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def record(
        self,
        action: AuditAction,
        object_id: str | None,
        actor_id: str | None,
        event_id: str | None,
        request_id: str,
        tx: Transaction,
    ) -> None:
        self.records.append(
            {
                "action": action.value,
                "object_id": object_id,
                "actor_id": actor_id,
                "event_id": event_id,
                "request_id": request_id,
            }
        )