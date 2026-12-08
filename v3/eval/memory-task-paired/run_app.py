"""A separate eight-run service lifecycle experiment through the GeneralTask Coding handoff."""

import hashlib
import json
import os
import random
import re
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from cases import ARMS, cases, prepare_project
from receipts import receipts
from receipts import save as save_receipts
from run import EVIDENCE, HERE, clip, get_baseline, history, save
from runtime import verify_runtime

from mgar_v3.general_agent.capabilities import CapabilityAccess
from mgar_v3.general_agent.coding import from_coding_request, to_coding_request
from mgar_v3.general_agent.coding_executor import CodingExecutor, CodingOptions
from mgar_v3.general_agent.coding_executor_contract import CODING_CAPABILITY
from mgar_v3.general_agent.graph import deterministic_plan
from mgar_v3.harness.coding_loop import ServicePlan
from mgar_v3.harness.service import (
    CodingTaskRequest,
    DeterministicCodingModel,
    HarnessCodingService,
)
from mgar_v3.memory.coding import references
from mgar_v3.settings import ROOT

pytest_plugins = ("conftest",)


def service_source(port, target):
    return f"""from http.server import BaseHTTPRequestHandler, HTTPServer

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == {target!r} else 404)
        self.end_headers()
        self.wfile.write(b"status local")

if __name__ == "__main__":
    with HTTPServer(("127.0.0.1", {port}), Health) as server:
        print("Ready on port", server.server_port, flush=True)
        server.serve_forever()
"""


class ServiceModel(DeterministicCodingModel):
    def __init__(self, task):
        super().__init__(
            task_kind="run_app", target_path="", old_text="", new_text="", test_argv=()
        )
        topic = re.fullmatch(r"Component ([a-z]+)\. .+", task.objective)[1]
        self.find = re.compile(r"Component " + topic + r" is maintained in (unit_[a-f0-9]+\.py)\.")
        self.read_from_reference = None
        self.calls = []

    def complete(self, request, cancellation):
        cancellation.ensure_active()
        ref = [
            m
            for m in request.messages
            if m.role == "user"
            and (
                m.name == "magr_memory_references"
                or m.content.startswith("Historical project references\n")
            )
        ]
        self.calls.append([len(ref), sum(len(m.content.encode()) for m in ref)])
        seen = [m for m in request.messages if m.role == "tool"]
        if not seen:
            for message in ref:
                if match := self.find.search(message.content):
                    self.read_from_reference = match[1]
                    return self._tool(request, "read_file", {"path": match[1]})
            return self._tool(request, "read_file", {"path": "CATALOG.md"})
        if match := self.find.search(seen[-1].content):
            return self._tool(request, "read_file", {"path": match[1]})
        return self._text(
            "Read the HTTP service entry; verify its configured readiness and cleanup."
        )


def graph(engine, project, goal):
    request = CodingTaskRequest(
        project_id=project["project_id"], objective=goal, task_kind="run_app"
    )
    spec = from_coding_request(request).model_copy(
        update={"allowed_capabilities": (CODING_CAPABILITY,)}
    )
    task = engine.general_tasks.create(project["project_id"], None, uuid4(), spec)
    node = engine.general_graphs.install(task.task_id, 1, 1, deterministic_plan(task.spec, 1))
    cap = engine.general_graphs.registry.definition(CODING_CAPABILITY)
    access = CapabilityAccess(
        project_id=project["project_id"],
        task_id=task.task_id,
        task_revision=1,
        capability_pins=(cap.identity(),),
        permissions=cap.permissions,
        max_risk="medium",
        workspace_write=True,
        resources=cap.upper_bound,
    )
    claim = engine.general_graphs.claim(
        task.task_id, 1, node.graph_revision, "work", access, context_tokens=8192
    )
    assert claim is not None
    return claim, access


def run_arm(engine, settings, harness, project, spec, case, arm, notes, legacy, models):
    begin = time.monotonic()
    goal = (
        f"Component {case['id']}. Run its declared HTTP service and verify readiness and cleanup."
    )
    context = ""
    ids = []
    if arm == "summary":
        ids = list(notes)
        context = clip((notes[i] for i in reversed(ids)), 512)
    elif arm == "original_magr":
        hits = legacy.search_memory(goal, commit=project["base_commit"], top_k=8).hits
        ids = [h.memory_id for h in hits if h.memory_id in notes]
        context = clip((notes[i] for i in ids), 512)

    # The experiment contributes only reference text, before the real immutable
    # dispatch hash is bound. The graph owns the projected task and all grants.
    def request(*args, **kwargs):
        return replace(
            to_coding_request(*args, **kwargs),
            product_context=context or "Use current source evidence when reporting the result.",
        )

    claim, access = graph(engine, project, goal)
    adapter = CodingExecutor(engine, harness)
    plan = ServicePlan(
        argv=("python3", case["path"]),
        mode="http",
        port=spec["port"],
        path=spec["path"],
        timeout_seconds=15,
    )
    with (
        patch("mgar_v3.general_agent.coding_executor.to_coding_request", request),
        patch(
            "mgar_v3.memory.coding.references", references if arm == "v2" else lambda *a, **k: None
        ),
    ):
        child = adapter.start(
            claim, access, CodingOptions(case["path"], approved=True, service_plan=plan)
        )
        native = harness.join_task(child, 170)
    task = engine.harness.get(child)
    model = models[-1]
    evidence = [
        r
        for r in native.get("service_receipts", [])
        if r["started"]
        and r["ready"]
        and r["stopped"]
        and tuple(r["argv"]) == plan.argv
        and r["tree_hash"] == native["tree_after"]
    ]
    ok = False
    if native["status"] == "completed" and evidence:
        graph_receipt = adapter.poll(claim, access)
        verified = adapter.verification(claim, access, verifier="independent-service-verifier")
        ok = bool(
            graph_receipt.get("node_receipt_sha256")
            and verified.outcome
            and engine.general_verification.publish(verified.report_id).state == "completed"
        )
    with engine.transaction() as c:
        count = c.execute(
            "SELECT count(*) n FROM app.usage_calls WHERE run_id=%s", (task["run_id"],)
        ).fetchone()["n"]
        paths = c.execute(
            "SELECT intent->'arguments'->>'path' path FROM app.harness_operations "
            "WHERE run_id=%s AND state='known' AND kind='tool' AND "
            "intent->>'name'='read_file'",
            (task["run_id"],),
        ).fetchall()
        hits = c.execute(
            "SELECT count(*) n FROM knowledge.memory_usage_events WHERE run_id=%s "
            "AND stage='retrieved'",
            (task["run_id"],),
        ).fetchone()["n"]
    used = bool(
        model.read_from_reference and any(r["path"] == model.read_from_reference for r in paths)
    )
    return dict(
        split=spec["split"],
        case="run-app-" + case["id"],
        arm=arm,
        kind="run_app",
        status=native["status"],
        success=ok,
        run=str(task["run_id"]),
        feedback=native.get("reason"),
        calls=count,
        captured_calls=len(model.calls),
        tools=native["tool_calls"],
        retrieved=hits if arm == "v2" else len(ids),
        selected_reference_used=used,
        requests_with_references=sum(n > 0 for n, _ in model.calls),
        reference_bytes=sum(b for _, b in model.calls),
        wrong_reference_used=used and model.read_from_reference != case["path"],
        input_tokens=None,
        output_tokens=None,
        provider_cache_tokens=None,
        external_cost_usd=0,
        human_reviews=0,
        latency_s=round(time.monotonic() - begin, 4),
        fixture=True,
        service_receipts=[
            {
                k: r.get(k)
                for k in (
                    "receipt_id",
                    "started",
                    "ready",
                    "stopped",
                    "log_sha256",
                    "probe_detail",
                    "cleanup_detail",
                    "tree_hash",
                    "command_handle_id",
                )
            }
            for r in evidence
        ],
        observed_lifecycle=[
            {
                k: r.get(k)
                for k in (
                    "ready",
                    "stopped",
                    "probe_detail",
                    "cleanup_detail",
                    "lifecycle",
                    "tree_hash",
                )
            }
            for r in native.get("service_receipts", [])
        ],
        native_service_receipt_count=len(native.get("service_receipts", [])),
        ga05_published=ok,
        limits=task["limits"],
    )


def test_service_arms(engine, settings, tmp_path):
    output = Path(os.environ["MI2_PAIRED_OUTPUT"]).resolve()
    assert output.is_relative_to(EVIDENCE.resolve()) and not output.exists()
    output.mkdir()
    case_bytes = (HERE / "run_app_freeze.json").read_bytes()
    config = json.loads(case_bytes)
    (output / "case-freeze.json").write_bytes(case_bytes)
    runtime = ROOT / "src/mgar_v3"
    attestation = verify_runtime(runtime)
    assert not settings.allow_paid and settings.router_mode == "fixture"
    settings.memory_context_tokens = 512
    settings.memory_retrieval_mode = "hybrid"
    settings.memory_intelligence_enabled = True
    population = cases()
    catalog = prepare_project(tmp_path / "navigation-fixture", population)
    by_name = {r["id"]: r for r in population}
    for spec in config["cases"]:
        path = tmp_path / "navigation-fixture" / by_name[spec["topic"]]["path"]
        path.write_text(service_source(spec["port"], spec["path"]))
    models = []

    def adapter(task):
        model = ServiceModel(task)
        models.append(model)
        return model

    harness = HarnessCodingService(
        settings.harness_root,
        actor=settings.local_actor,
        image_lock=settings.harness_image_lock,
        engine=engine,
        model_factory=adapter,
    )
    project = harness.register_project(str(tmp_path / "navigation-fixture"))
    scoped, notes, gen, idx = history(engine, settings, project, population, catalog)
    baseline, _ = get_baseline()
    legacy = baseline(scoped)
    manifest = {
        **attestation,
        "case_reference_runtime": config["runtime_sha"],
        "generation": str(gen),
        "index_manifest": idx,
        "encoder_signature": idx["signature"],
        "corpus_sha256": hashlib.sha256("\n".join(catalog).encode()).hexdigest(),
        "case_freeze_sha256": hashlib.sha256(case_bytes).hexdigest(),
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "fixture_model": config["model"],
        "external_cost_usd": 0,
    }
    save(output / "manifest.json", manifest)
    rows = []
    smoke = os.environ.get("MI2_SERVICE_DEV_ONLY") == "1"
    for spec in config["cases"][: 1 if smoke else 2]:
        if spec["split"] == "holdout":
            assert all(r["success"] for r in rows), "Development service failed before holdout"
        arms = list(ARMS)
        random.Random("run-app-v1:" + spec["topic"]).shuffle(arms)
        for arm in arms:
            try:
                row = run_arm(
                    engine,
                    scoped,
                    harness,
                    project,
                    spec,
                    by_name[spec["topic"]],
                    arm,
                    notes,
                    legacy,
                    models,
                )
            except Exception as exc:
                row = {
                    "split": spec["split"],
                    "case": "run-app-" + spec["topic"],
                    "arm": arm,
                    "kind": "run_app",
                    "success": False,
                    "status": "error",
                    "external_cost_usd": 0,
                    "reason": getattr(exc, "code", type(exc).__name__),
                    "details": str(exc)[:240],
                }
            rows.append(row)
            with (output / "tasks.jsonl").open("a") as stream:
                stream.write(json.dumps(row, default=str) + "\n")
            print(spec["split"], arm, row["status"], row.get("reason", ""), flush=True)
    with engine.transaction() as conn:
        save_receipts(output / "operation-budget-receipts.jsonl", receipts(conn, manifest))
    assert verify_runtime(runtime) == attestation
    assert len({r["run"] for r in rows if r.get("run")}) == (4 if smoke else 8)
    assert all(r["success"] for r in rows)
