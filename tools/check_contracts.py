"""Перевірка проєктних контрактів і фікстур з ТЗ. Запуск з будь-якого каталогу."""
import json
import re
from datetime import datetime
from itertools import permutations
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]


def read_json(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def iter_refs(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "$ref":
                yield item
            else:
                yield from iter_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from iter_refs(item)


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def expected_score(facts, policy):
    earliest = {}
    for fact in facts:
        if fact["correct"]:
            key = timestamp(fact["received_at"]), fact["ingress_id"], fact["submission_id"]
            entry = fact["entry_id"]
            earliest[entry] = min(key, earliest.get(entry, key))
    if not earliest:
        return None, {}
    winner = min(earliest, key=earliest.get)
    ordinary = max(policy["floor"], policy["base_points"] - policy["decay"] * (len(earliest) - 2))
    return winner, {e: policy["first_points"] if e == winner else ordinary for e in earliest}


def check():
    types = read_json("contracts/types.schema.json")
    registry = read_json("contracts/names.json")
    api = read_json("contracts/openapi.json")
    spec = read_json("examples/Competition_Contract_Examples.json")
    samples = read_json("examples/Boundary_Examples.json")
    defs = types["$defs"]
    require(set(defs) == set(registry["transport_types"]), "Різний перелік типів")
    canonical = json.loads(json.dumps(defs).replace("#/$defs/", "#/components/schemas/"))
    require(api["components"]["schemas"] == canonical, "JSON Schema і OpenAPI розійшлись")
    for ref in iter_refs(api):
        require(ref.startswith("#/components/schemas/") and ref.rsplit("/", 1)[1] in defs, ref)
    for name, schema in defs.items():
        Draft202012Validator.check_schema(schema)
        for ref in iter_refs(schema):
            require(ref.startswith("#/$defs/") and ref.rsplit("/", 1)[1] in defs, ref)

    def validator(name):
        return Draft202012Validator({"$defs": defs, "$ref": "#/$defs/" + name}, format_checker=FormatChecker())

    for key, name in {"receipt":"SubmissionReceipt", "progress":"SolvedTaskSet", "context":"TaskAccessContext", "leaderboard":"LeaderboardPage"}.items():
        validator(name).validate(samples[key])
    facts, policy = spec["checked_facts"], spec["scoring"]
    validator("ScoringConfig").validate(policy)
    require(spec["contract_version"] == registry["fixture_contract_version"], "Невідома версія фікстури")
    for fact in facts:
        validator("CheckedSubmission").validate(fact)
    for case in spec["submit_cases"]:
        validator("SubmissionCreate").validate({"answer":case["answer"]})
        require(spec["members"][case["author_id"]] == case["entry_id"], case["case_id"])
        f = next(f for f in facts if f["submission_id"] == case["case_id"])
        task = next(t for t in spec["tasks"] if t["task_id"] == case["task_id"])
        require(f["correct"] == (case["answer"].strip() == task["demo_answer"].strip()), case["case_id"])
        for k in ("event_id", "task_id", "entry_id", "received_at", "ingress_id"):
            require(f[k] == case[k], f"Хибна прив’язка {case['case_id']} / {k}")
    for case in spec["catalog_cases"]:
        visible = []
        for task in spec["tasks"]:
            if task["unlock"] == "at_start" or (task["unlock"] == "after_solve" and task["prerequisite"] in case["solved_tasks"]) or (task["unlock"] == "at_time" and timestamp(case["at"]) >= timestamp(task["opens_at"])):
                visible.append(task["task_id"])
        require(visible == case["open_tasks"], "Помилка сценарію доступу")
    for d in spec["deadline_cases"]:
        eligible = timestamp(spec["event"]["start_at"]) <= timestamp(d["received_at"]) < timestamp(spec["event"]["end_at"])
        require(eligible == d["eligible"], "Помилка контролю дедлайну")
    for i, row in enumerate(spec["expected_after_each_fact"]):
        winner, points = expected_score(facts[:i+1], policy)
        require(row["after"] == facts[i]["submission_id"] and (winner, points) == (row["first"],row["points"]), row["after"])
    target = spec["expected_final"]
    for order in permutations(facts):
        winner, points = expected_score(order, policy)
        ranks = {e: 1+sum(v>score for v in points.values()) for e,score in points.items()}
        require(winner == "G1" and points == spec["expected_after_each_fact"][-1]["points"] and ranks == target["rank"] and sum(points.values()) == target["total_points"], "Помилка контрольного обчислення для перестановки")
    require({r["entry_id"]:r["points"] for r in samples["leaderboard"]["rows"]} == points, "Бали прикладу рейтингу")
    require({r["entry_id"]:r["rank"] for r in samples["leaderboard"]["rows"]} == target["rank"], "Місця прикладу рейтингу")
    require(not validator("SubmissionCreate").is_valid({"answer":"x","received_at":facts[0]["received_at"]}), "API допускає час від користувача")
    require(not validator("CheckedSubmission").is_valid({**facts[0],"correct":"true"}), "correct має бути boolean")
    require(not validator("CheckedSubmission").is_valid({**facts[0],"received_at":"2026-12-01 18:00"}), "Час мусить бути UTC")
    for n, k in (("entities","model"),("entities","table"),("classes","name"),("operations","operation_id"),("shared_variables","name")):
        vals = [row[k] for row in registry[n]]
        require(len(vals)==len(set(vals)),f"Дубль {n}.{k}")
    expected_ops = {(o["method"].lower(),o["path"],o["operation_id"]) for o in registry["operations"]}
    actual_ops = set()
    for path, methods in api["paths"].items():
        for method, op in methods.items():
            actual_ops.add((method,path,op["operationId"]))
            declared = {p["name"] for p in op.get("parameters",[]) if p["in"]=="path" and p["required"]}
            require(set(re.findall(r"\{(\w+)\}",path)) == declared,path)
    require(actual_ops == expected_ops, "Словник HTTP відрізняється від OpenAPI")
    print(f"OK: {len(actual_ops)} HTTP operations, {len(defs)} types, {len(registry['entities'])} database entities, {len(registry['classes'])} classes and ports. Fixture total: {target['total_points']}.")
    print("Verified contract data and independent reference calculations. Runtime and load tests are separate.")


if __name__ == "__main__":
    check()
