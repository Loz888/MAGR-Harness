"""T55: three independent HTTP tasks, real host receipts and a restarted service worker."""

import hashlib
import json
from types import SimpleNamespace
from uuid import UUID

import httpx
from fastapi.testclient import TestClient
from mi2_index_fixtures import Encoder
from pydantic import SecretStr
from test_mi2_service import wait_for
from test_v33_memory_agent import _input

from mgar_v3.api import create_app
from mgar_v3.memory import extraction, jobs
from mgar_v3.repository_analysis.domain import AnalysisModelConfig
from mgar_v3.repository_analysis.model import DeepSeekAnalysisModel

FACT = "Deterministic offline fixture used by RepoSage engineering tests."


def _reply(model, value):
    return httpx.Response(
        200,
        json={
            "id": "fixture-t55",
            "model": model,
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            "choices": [
                {
                    "message": {"role": "assistant", "content": json.dumps(value)},
                    "finish_reason": "stop",
                }
            ],
        },
    )


def test_lifespan_derives_validated_procedure_after_three_http_task_families(
    settings, engine, monkeypatch
):
    received = set()
    batches = []
    scoped = settings.model_copy(update={"deepseek_api_key": SecretStr("fixture-in-process")})
    monkeypatch.setattr("mgar_v3.rag.bge.BGEClient", lambda _: Encoder())

    def analysis_wire(request):
        body = json.loads(request.content)
        received.add(hashlib.sha256(request.content).hexdigest())
        prompt = json.loads(body["messages"][1]["content"])
        if "source_checks" in prompt:
            return _reply(body["model"], {"accepted": True, "summary": "Pinned source checked."})
        read = next((e for e in prompt["history"] if e.get("tool") == "read_file"), None)
        if read:
            assert FACT in read["content"]
            claim = {"statement": FACT, "quote": FACT, "evidence_id": read["evidence_id"]}
            decision = {
                "action": "final",
                "thought": "README source checked.",
                "report": {
                    "conclusion": FACT,
                    "structure": "README defines the fixture purpose.",
                    "key_files": [claim],
                    "findings": [claim],
                },
            }
        else:
            used = [n for n in prompt["relevant_memories"] if FACT in n["text"]]
            decision = {
                "action": "tool",
                "thought": "Read the pinned README and check the statement.",
                "tool_calls": [{"tool": "read_file", "path": "README.md"}],
                "memory_adoptions": [{"memory_id": n["memory_id"], "tool_index": 0} for n in used],
            }
        return _reply(body["model"], decision)

    def memory_wire(request):
        body = json.loads(request.content)
        env = json.loads(body["messages"][1]["content"])
        sources = env["fields"]
        ref = next(k for k, v in sources.items() if k.startswith("evidence:") and FACT in v)
        candidate = {
            "proposed_kind": "episodic",
            "outcome": env["outcome"],
            "summary": FACT,
            "facts": [{"claim": FACT, "quote": FACT, "source_ref": ref}],
        }
        candidates = [] if batches else [candidate]
        cases = env.get("support_cases")
        if cases:
            candidates = [
                {
                    **candidate,
                    "proposed_kind": "procedural",
                    "method": {
                        "purpose": FACT,
                        "preconditions": ["pinned_version", "document_available"],
                        "steps": [
                            {
                                "step_id": "open",
                                "action": "read_document",
                                "argument": cases[0]["path"],
                                "expected_observation": "loaded",
                                "source_event": cases[0]["support_event"],
                            },
                            {
                                "step_id": "check",
                                "action": "find_quote",
                                "argument": FACT,
                                "expected_observation": "found",
                                "source_event": cases[1]["support_event"],
                            },
                        ],
                        "success_checks": ["found"],
                        "stop_conditions": ["missing_source", "missing_quote"],
                    },
                }
            ]
        batches.append("promote" if cases else "extract")
        return _reply(
            body["model"],
            {
                "schema_version": "memory-extraction-v2",
                "source_event_hash": env["source_event_hash"],
                "candidates": candidates,
            },
        )

    fake_profile = extraction.ModelProfile(
        purpose="magr-memory-intelligence-v2",
        project_id=scoped.project_id,
        repository="octo/example",
        actor=scoped.local_actor,
        model_id="fixture:t55",
        price_version="fixture",
        max_calls=4,
        max_cost_micros=1000,
        input_micros_per_million=1,
        output_micros_per_million=1,
        max_input_bytes=60000,
        max_output_tokens=1024,
    )

    def profile(settings):
        assert (settings.repository, settings.project_id, settings.local_actor) == (
            fake_profile.repository,
            fake_profile.project_id,
            fake_profile.actor,
        )
        return fake_profile

    # Preserve the service consumer, job fee ledger, dispatch and actual request callbacks.
    # Only the independent fixture grant, provider wire and document encoder are substituted.
    monkeypatch.setattr(extraction, "authorize", profile)
    monkeypatch.setattr(
        extraction,
        "httpx",
        SimpleNamespace(
            Client=lambda **_: httpx.Client(transport=httpx.MockTransport(memory_wire)),
            Timeout=httpx.Timeout,
        ),
    )
    wire = httpx.Client(transport=httpx.MockTransport(analysis_wire))
    model = DeepSeekAnalysisModel(scoped, AnalysisModelConfig(), client=wire)
    monkeypatch.setattr("mgar_v3.repository_analysis.service.FixtureAnalysisModel", lambda: model)

    def client(background=True):
        return TestClient(
            create_app(scoped, engine, run_background=background),
            base_url="http://127.0.0.1",
            headers={"X-MGAR-Token": settings.local_token.get_secret_value()},
        )

    def submit(web, objective, number):
        response = web.post(
            "/api/v3/repository-analyses",
            json=_input(objective, "t55-task-" + str(number)).model_dump(mode="json"),
        )
        assert response.status_code == 202, response.text
        return UUID(response.json()["run_id"])

    def done(run):
        with jobs.connect(scoped) as conn:
            j = conn.execute(
                "SELECT j.status,j.reason FROM knowledge.memory_jobs j JOIN "
                "knowledge.memory_source_events s USING(source_event_id) "
                "WHERE s.run_id=%s AND job_type='extract'",
                (run,),
            ).fetchone()
            status = conn.execute(
                "SELECT status,reason_code FROM app.runs WHERE run_id=%s", (run,)
            ).fetchone()
            assert status["status"] not in {"failed", "cancelled"}, status
            assert not j or j["status"] not in {"failed", "blocked"}, j
            return j and j["status"] == "completed"

    with wire, client() as web:
        first = submit(web, "Identify the documented purpose of the README fixture.", 1)
        wait_for(lambda: done(first))
        with jobs.connect(scoped) as conn:
            mid = conn.execute(
                "SELECT memory_id FROM knowledge.memory_strategy_origins"
            ).fetchone()["memory_id"]

        def indexed():
            r = web.get(
                "/api/v3/memory/search",
                params={"repository": "octo/example", "q": "README fixture"},
            )
            return r.status_code == 200 and str(mid) in {h["memory_id"] for h in r.json()["hits"]}

        wait_for(indexed)
        second = submit(web, "Check whether the README supports offline engineering tests.", 2)
        wait_for(lambda: done(second))
        lineage_url = f"/api/v3/memory/records/{mid}/lineage?repository=octo/example"
        counts = web.get(lineage_url).json()
        assert (counts["independent_successes"], counts["verified_reuse_successes"]) == (2, 1)
        with jobs.connect(scoped) as conn:
            assert not conn.execute("SELECT 1 FROM knowledge.memory_active_procedures").fetchone()

    with client(False) as paused:
        third = submit(
            paused, "Verify the recorded RepoSage fixture purpose for the build guide.", 3
        )
    with httpx.Client(transport=httpx.MockTransport(analysis_wire)) as new_wire:
        model.client = new_wire
        with client() as restarted:
            wait_for(lambda: done(third))

            def child():
                with jobs.connect(scoped) as conn:
                    return conn.execute(
                        "SELECT memory_id FROM knowledge.memory_active_procedures"
                    ).fetchone()

            child_id = wait_for(child)["memory_id"]

            def searchable():
                hits = restarted.get(
                    "/api/v3/memory/search",
                    params={"repository": "octo/example", "q": "README fixture"},
                ).json()["hits"]
                return {str(child_id), str(mid)} <= {h["memory_id"] for h in hits}

            wait_for(searchable)
            counts = restarted.get(lineage_url).json()
            assert (counts["independent_successes"], counts["verified_reuse_successes"]) == (3, 2)
    with jobs.connect(scoped) as conn:
        ledger = conn.execute(
            "SELECT family_id,request_hash,outcome FROM knowledge.memory_usage_events "
            "WHERE memory_id=%s AND stage='outcome_recorded'",
            (mid,),
        ).fetchall()
        assert len(ledger) == len({r["family_id"] for r in ledger}) == 2
        assert all(r["request_hash"] in received and r["outcome"] == "success" for r in ledger)
        attempts = conn.execute(
            "SELECT validation_receipts FROM knowledge.memory_promotion_attempts WHERE child_id=%s",
            (child_id,),
        ).fetchone()
        assert [c["status"] for c in attempts["validation_receipts"]["checks"]] == [
            "passed",
            "passed",
            "passed",
            "stopped",
            "stopped",
        ]
        assert (
            conn.execute(
                "SELECT count(*) n FROM knowledge.memory_model_calls WHERE state='known'"
            ).fetchone()["n"]
            == 4
        )
    assert batches == ["extract", "extract", "extract", "promote"]
