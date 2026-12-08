"""Run only against the disposable PostgreSQL database allocated by the repository test fixture."""

import ast
import hashlib
import json
import os
import platform
import random
import subprocess
import sys
import time
import types
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import test_mi2_admission as observations
from adapter import FixtureModel
from cases import ARMS, BASELINE, cases, example_result, expression, frozen, prepare_project
from test_mi2_index import build

from mgar_v3.context.compactor import estimate_tokens
from mgar_v3.harness.contracts import ModelMessage
from mgar_v3.harness.service import CodingTaskRequest, HarnessCodingService
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.intelligence import MemoryIntelligence
from mgar_v3.rag.bge import BGEClient
from mgar_v3.settings import ROOT

pytest_plugins = ("conftest",)

HERE = Path(__file__).resolve().parent
EVIDENCE = HERE.parents[2] / "docs/memory-intelligence-v2/evidence/.local"
PREFIX = "Historical project references\n"


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, default=str, indent=2) + "\n")


def get_baseline():
    source = subprocess.check_output(
        ["git", "show", BASELINE + ":v3/src/mgar_v3/memory/retrieval.py"]
    )
    mod = types.ModuleType("frozen_magr_retrieval")
    sys.modules[mod.__name__] = mod
    exec(compile(source, "frozen_magr_retrieval.py", "exec"), mod.__dict__)
    return mod.MemoryRetriever, hashlib.sha256(source).hexdigest()


def history(engine, cfg, project, population, catalog):
    scoped = cfg.model_copy(update={"repository": project["repository"]})
    svc = MemoryIntelligence(engine, scoped)
    notes = {}
    with patch.object(observations, "COMMIT", project["base_commit"]):
        for case, line in sorted(
            zip(population, catalog, strict=True),
            key=lambda pair: hashlib.sha256(pair[0]["id"].encode()).digest(),
        ):
            with patch.object(observations, "FACT", line):
                rid = observations._run(scoped, "Document repository navigation for " + case["id"])
                observations._read(scoped, rid, "docs/" + case["id"] + ".md")
                observations._verdict(scoped, rid, line)
                with engine.transaction() as conn:
                    source = conn.execute(
                        "SELECT source_event_id FROM knowledge.memory_source_events "
                        "WHERE run_id=%s",
                        (rid,),
                    ).fetchone()["source_event_id"]
                row = svc.extract(source)[0]
                assert row["status"] == "accepted"
                notes[row["formal_id"]] = line
    index = IndexService(scoped, engine=engine)
    gen, manifest = build(index)
    return scoped, notes, gen, manifest


def clip(lines, cap):
    text = ""
    for line in lines:
        trial = PREFIX + (text + "\n" + line).strip()
        if estimate_tokens(ModelMessage(role="user", content=trial)) > cap:
            break
        text = (text + "\n" + line).strip()
    return PREFIX + text if text else ""


def judge(case, outcome):
    if outcome["status"] != "completed":
        return False
    if case["kind"] == "inspect":
        return (
            case["path"] in outcome["summary"]
            and "Return expression: " + expression(case["op"]) in outcome["summary"]
        )
    # Parse the restricted fixture function separately after execution; the verifier is outside
    # the task workspace and never executes arbitrary file contents.
    changed = [c["path"] for c in outcome["changes"]]
    if changed != [case["path"]] or outcome["tests"]["failed"] or outcome["tests"]["run"] < 1:
        return False
    module = ast.parse((Path(outcome["workspace_path"]) / case["path"]).read_text())
    if len(module.body) != 1:
        return False
    fn = module.body[0]
    if (
        not isinstance(fn, ast.FunctionDef)
        or len(fn.body) != 1
        or not isinstance(fn.body[0], ast.Return)
    ):
        return False
    expr = ast.unparse(fn.body[0].value)
    permitted = {
        "a + b": lambda a, b: a + b,
        "a - b": lambda a, b: a - b,
        "a * b": lambda a, b: a * b,
        "min(a, b)": min,
        "max(a, b)": max,
    }
    return expr in permitted and all(
        permitted[expr](a, b) == example_result(case["op"], a, b)
        for a, b in ((-9, 2), (0, -7), (3, 13))
    )


def coding_row(engine, settings, service, project, case, arm, models, notes, legacy):
    started = time.monotonic()
    ids = []
    if arm == "original_magr":
        ranked = legacy.search_memory(case["goal"], commit=project["base_commit"], top_k=8)
        ids = [h.memory_id for h in ranked.hits if h.memory_id in notes]
        context = clip((notes[x] for x in ids), settings.memory_context_tokens)
    elif arm == "summary":
        ids = list(notes)
        context = clip((notes[x] for x in reversed(ids)), settings.memory_context_tokens)
    else:
        context = ""
    req = CodingTaskRequest(
        project_id=project["project_id"],
        objective=case["goal"],
        task_kind=case["kind"],
        approved=case["kind"] != "inspect",
        target_path=case["path"],
        old_text="def calculate(a, b):" if case["kind"] != "inspect" else "",
        test_command=""
        if case["kind"] == "inspect"
        else "python3 -m unittest -v test_" + case["id"],
        product_context=context or "Use current source evidence when reporting the result.",
    )
    before = len(models)
    result = service.create_task(req)
    model = models[-1] if len(models) > before else None
    calls = model.calls if model else []
    task = engine.harness.get(result["task_id"])
    with engine.transaction() as conn:
        usage = conn.execute(
            "SELECT stage,count(*) n FROM knowledge.memory_usage_events "
            "WHERE run_id=%s GROUP BY stage",
            (task["run_id"],),
        ).fetchall()
        ledger = conn.execute(
            "SELECT count(*) n FROM app.usage_calls WHERE run_id=%s", (task["run_id"],)
        ).fetchone()["n"]
        actions = conn.execute(
            "SELECT intent FROM app.harness_operations WHERE run_id=%s AND kind='tool' "
            "AND state='known' ORDER BY created_at",
            (task["run_id"],),
        ).fetchall()
    actual = [
        a["intent"].get("arguments", {}).get("path")
        for a in actions
        if a["intent"].get("name") == "read_file"
    ]
    use = bool(model and model.used_path and model.used_path in actual)
    return {
        "case": case["id"],
        "kind": case["kind"],
        "split": case["split"],
        "arm": arm,
        "status": result["status"],
        "success": judge(case, result),
        "feedback": result.get("blocked_reason") or result.get("reason"),
        "run": str(task["run_id"]),
        "calls": ledger,
        "captured_calls": len(calls),
        "tools": result["tool_calls"],
        "latency_s": round(time.monotonic() - started, 4),
        "input_tokens": None,
        "output_tokens": None,
        "provider_cache_tokens": None,
        "external_cost_usd": 0,
        "fixture": True,
        "human_reviews": 0,
        "reference_bytes": sum(c["reference_bytes"] for c in calls),
        "requests_with_references": sum(c["references"] > 0 for c in calls),
        "selected_reference_used": use,
        "wrong_reference_used": bool(use and model and model.used_path != case["path"]),
        "retrieved": sum(u["n"] for u in usage if u["stage"] == "retrieved")
        if arm == "v2"
        else len(ids),
        "usage_receipts": {r["stage"]: r["n"] for r in usage},
        "first_read": actual[0] if actual else None,
        "command_receipts": len(result.get("commands", [])),
    }


def general_row(engine, split, arm):
    from test_general_agent_ga02 import allowed
    from test_general_agent_ga05 import capture, draft, pin, put, ready_for_review

    from mgar_v3.general_agent.contracts import SourceRef
    from mgar_v3.general_agent.verification_contracts import Citation

    begin = time.monotonic()
    label = {"dev": "release notes", "holdout": "operating hours"}[split]
    statement = "The " + label + " are documented in the current handbook."
    src = SourceRef(
        kind="web", reference="https://docs.example.test/" + label.replace(" ", "-"), version="v1"
    )
    value = allowed().model_copy(
        update={"source_refs": (src,), "goal": "Verify the handbook's " + label}
    )
    task = ready_for_review(engine, value)
    proof = put(engine, (statement + "\n").encode())
    report = put(engine, (statement + "\nSource: " + src.reference + "\n").encode())
    step = Citation(
        id="citation",
        kind="citation",
        output_id="result",
        source=src,
        excerpt=statement,
        source_sha256=proof,
        max_age_seconds=120,
    )
    store, key = pin(engine, task, step)
    capture(store, key, step.id, proof, source=src)
    verified = store.verify(key, draft(report), verifier="verifier")
    done = store.publish(verified.report_id)
    return {
        "case": "general-" + split,
        "kind": "general",
        "arm": arm,
        "split": split,
        "status": done.state,
        "success": done.state == "completed" and verified.status == "verified",
        "calls": 0,
        "tools": 0,
        "input_tokens": None,
        "output_tokens": None,
        "provider_cache_tokens": None,
        "external_cost_usd": 0,
        "requests_with_references": 0,
        "retrieved": 0,
        "selected_reference_used": False,
        "wrong_reference_used": False,
        "human_reviews": 0,
        "latency_s": round(time.monotonic() - begin, 4),
        "fixture": True,
        "note": "Project memory is not injected by this verifier-only entry.",
    }


def test_matrix(engine, settings, tmp_path):
    output = Path(os.environ["MI2_PAIRED_OUTPUT"]).resolve()
    assert output.is_relative_to(EVIDENCE.resolve()) and not output.exists()
    output.mkdir(parents=True)
    assert json.loads((HERE / "freeze.json").read_text()) == json.loads(json.dumps(frozen()))
    smoke = os.environ.get("MI2_PAIR_SMOKE") == "1"
    assert settings.router_mode == "fixture" and not settings.allow_paid
    settings.memory_context_tokens = 512
    settings.memory_retrieval_mode = "hybrid"
    population = cases()
    catalog = prepare_project(tmp_path / "navigation-fixture", population)
    settings.memory_intelligence_enabled = True
    active_arm = ContextVar("active_arm", default="none")
    captured_models = ContextVar("captured_models")

    def adapter(req):
        m = FixtureModel(req)
        captured_models.get().append(m)
        return m

    service = HarnessCodingService(
        settings.harness_root,
        actor=settings.local_actor,
        image_lock=settings.harness_image_lock,
        engine=engine,
        model_factory=adapter,
    )
    project = service.register_project(str(tmp_path / "navigation-fixture"))
    print(
        "freeze",
        len(population),
        "historical observations and independent judge, building index",
        flush=True,
    )
    scoped, notes, generation, manifest = history(engine, settings, project, population, catalog)
    print("indexed", len(notes), flush=True)
    baseline, base_hash = get_baseline()
    legacy = baseline(scoped)
    sources = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in HERE.iterdir() if p.is_file()
    }
    runtime = ROOT / "src" / "mgar_v3"
    runtime_paths = sorted(
        [
            *runtime.glob("harness/*.py"),
            *runtime.glob("memory/*.py"),
            *runtime.glob("rag/*.py"),
            *runtime.glob("coordination/*.py"),
        ]
    )

    def runtime_digest():
        h = hashlib.sha256()
        for path in runtime_paths:
            h.update(str(path.relative_to(runtime)).encode())
            h.update(path.read_bytes())
        return h.hexdigest()

    pinned_runtime = runtime_digest()
    started = datetime.now(UTC)
    save(
        output / "manifest.json",
        {
            "source_sha": os.environ.get("MI2_PAIRED_RUNTIME_SHA")
            or subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            "frozen_files": sources,
            "start_utc": started.isoformat(),
            "runtime_sha256": pinned_runtime,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "sandbox_image": json.loads(settings.harness_image_lock.read_text())["image_id"],
            "encoder_signature": BGEClient(scoped).signature,
            "budget": {
                "memory_tokens": 512,
                "context_mode": "Harness unmodified deterministic limits",
                "provider_budget_usd": 0,
                "future_task_writeback": False,
            },
            "original_retrieval_sha256": base_hash,
            "generation": str(generation),
            "index_manifest": manifest,
            "note_count": len(notes),
            "corpus_sha256": hashlib.sha256("\n".join(catalog).encode()).hexdigest(),
            "fixture_model": frozen()["model"],
            "paired_concurrency": 4,
            "purpose": "Isolated offline fixture experiment using normal task and tool authorities",
            "external_cost_usd": 0,
            "smoke": smoke,
        },
    )
    from mgar_v3.memory.coding import references as production_references

    def configured_references(store, binding, budget):
        if active_arm.get() == "v2":
            return production_references(store, binding, budget)
        return None

    def evaluate(case, arm):
        active_arm.set(arm)
        models = []
        captured_models.set(models)
        begin = time.monotonic()
        try:
            if case["kind"] == "general":
                return general_row(engine, case["split"], arm)
            return coding_row(engine, settings, service, project, case, arm, models, notes, legacy)
        except Exception as exc:
            print(case["id"], arm, type(exc).__name__, str(exc)[:240], flush=True)
            return {
                "case": case["id"],
                "arm": arm,
                "kind": case["kind"],
                "split": case["split"],
                "status": "error",
                "success": False,
                "reason": getattr(exc, "code", type(exc).__name__),
                "elapsed_s": round(time.monotonic() - begin, 4),
                "external_cost_usd": 0,
            }

    records = []
    queue = population[:4] if smoke else population
    controls = [
        {"split": s, "id": "general-" + s, "kind": "general"}
        for s in (["dev"] if smoke else ["dev", "holdout"])
    ]
    with (
        patch("mgar_v3.memory.coding.references", configured_references),
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        schedule = sorted(queue + controls, key=lambda c: c["split"] == "holdout")
        for case in schedule:
            if case["split"] == "holdout" and not any(r["split"] == "holdout" for r in records):
                assert not any(r["status"] == "error" for r in records), (
                    "Fix the dev runner before holdout"
                )
            order = list(ARMS)
            random.Random("909:" + case["id"]).shuffle(order)
            futures = [pool.submit(evaluate, case, arm) for arm in order]
            for future in futures:
                row = future.result()
                records.append(row)
                with (output / "tasks.jsonl").open("a") as stream:
                    stream.write(json.dumps(row, default=str) + "\n")
            print(case["id"], len(records), flush=True)
    finished = datetime.now(UTC)
    from receipts import receipts
    from receipts import save as save_receipts

    with engine.transaction() as conn:
        operations = receipts(conn, json.loads((output / "manifest.json").read_text()))
    save_receipts(output / "operation-budget-receipts.jsonl", operations)
    final_runtime = runtime_digest()
    save(
        output / "completion.json",
        {
            "finish_utc": finished.isoformat(),
            "seconds": (finished - started).total_seconds(),
            "expected_runs": 20 if smoke else 168,
            "observed_runs": len(records),
            "runtime_before": pinned_runtime,
            "runtime_after": final_runtime,
            "runtime_changed_during_execution": pinned_runtime != final_runtime,
        },
    )
    assert len(records) == (20 if smoke else 168)
    assert not any(r["status"] == "error" for r in records)
