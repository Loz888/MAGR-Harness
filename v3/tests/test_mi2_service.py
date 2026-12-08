"""Normal service startup, restart with a backlog, and the final Coding request boundary."""

import time

from fastapi.testclient import TestClient
from mi2_index_fixtures import Encoder
from mi2_service_fixtures import install_model_fixtures
from test_harness_v4_h11_service import _CountingModel, _request, _service
from test_mi2_admission import transport  # noqa: F401
from test_mi2_index import build, seed
from test_v33_memory_agent import _input

from mgar_v3.api import create_app
from mgar_v3.memory.hybrid import IndexService


def wait_for(check, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = check()
        if found:
            return found
        time.sleep(0.2)
    raise AssertionError("Service did not satisfy its completion condition")


def test_api_consumes_verdict_indexes_and_recovers_after_restart(settings, engine, monkeypatch):
    settings.memory_intelligence_enabled = True
    settings.memory_maintenance_interval = 0.1
    settings.repository = "octo/example"
    install_model_fixtures(monkeypatch, settings)
    headers = {"X-MGAR-Token": settings.local_token.get_secret_value()}
    path = "/api/v3/memory/status?repository=octo/example"

    def client():
        return TestClient(
            create_app(settings, engine), base_url="http://127.0.0.1:18080",
            client=("127.0.0.1", 51420), headers=headers
        )

    with client() as web:
        assert web.get(path, headers={"X-MGAR-Token": "invalid"}).status_code == 401
        spec = _input("trace the startup path", "mi2-http-1")
        created = web.post("/api/v3/repository-analyses", json=spec.model_dump(mode="json"))
        assert created.status_code == 202, created.text

        def indexed():
            response = web.get(path)
            assert response.status_code == 200, response.text
            return next(
                (
                    r["memory_id"]
                    for r in response.json()["recent_candidates"]
                    if r["index_state"] == "indexed" and r["lifecycle"] == "active"
                ),
                None,
            )

        mid = wait_for(indexed)
        first = web.get("/api/v3/memory/records/" + mid, params={"repository": "octo/example"})
        assert first.json()["source"]["source_type"] == "verdict"
        index = web.get(path).json()["index"]
        for op, body in (("verify", None), ("activate", {"expected_active": None})):
            other = web.post(
                f"/api/v3/memory/generations/{index['generation_id']}/{op}",
                params={"repository": "other/example"},
                json=body,
            )
            assert other.status_code == 404
        future = web.get(
            "/api/v3/memory/search",
            params={
                "repository": "octo/example",
                "q": "startup",
                "wait_through_revision": index["source_revision"] + 1,
                "timeout_seconds": 0,
            },
        )
        assert future.status_code == 503

    # A second HTTP submission while the worker is stopped leaves a durable queued run.
    with TestClient(
        create_app(settings, engine, run_background=False),
        base_url="http://127.0.0.1",
        headers=headers,
    ) as paused:
        second = paused.post(
            "/api/v3/repository-analyses",
            json=_input("inspect the startup route", "mi2-http-2").model_dump(mode="json"),
        )
        assert second.status_code == 202
        rid = second.json()["run_id"]

    with client() as restarted:

        def caught_up():
            records = restarted.get(path).json()["recent_candidates"]
            return sum(r["index_state"] == "indexed" for r in records) == 2

        wait_for(caught_up)
        assert (
            restarted.get("/api/v3/repository-analyses/" + rid).json()["run"]["run_status"]
            == "succeeded"
        )
        search = restarted.get(
            "/api/v3/memory/search",
            params={
                "repository": "octo/example",
                "q": "startup",
                "top_k": 8,
            },
        )
        assert mid in {hit["memory_id"] for hit in search.json()["hits"]}
        source = first.json()["source"]["source_event_id"]
        origin = "http://127.0.0.1:18080"
        session = restarted.post(
            "/api/v3/auth/setup", headers={"Origin": origin},
            json={"username": "service-owner", "password": "isolated-service-test-owner"},
        )
        assert session.status_code == 201, session.text
        assert restarted.post(
            "/api/v3/memory/sources/" + source + "/revoke",
            params={"repository": "octo/example"},
            headers={"Origin": origin, "X-CSRF-Token": session.json()["csrf_token"]},
            json={"reason": "fixture source withdrawn"},
        ).json()["revoked"]
        assert mid not in {
            hit["memory_id"]
            for hit in restarted.get(
                "/api/v3/memory/search", params={"repository": "octo/example", "q": "startup"}
            ).json()["hits"]
        }


def test_real_coding_loop_records_request_without_awarding_reuse(
    engine, settings, tmp_path, monkeypatch
):
    settings.memory_intelligence_enabled = True
    encoder = Encoder()
    monkeypatch.setattr("mgar_v3.rag.bge.BGEClient", lambda _: encoder)
    model = _CountingModel()
    service = _service(engine, settings, model)
    request = _request(service, tmp_path)
    repo = service.list_projects()[0]["repository"]
    index = IndexService(settings.model_copy(update={"repository": repo}), engine=engine)
    (mid,) = seed(index, ["Inspect source.py to find the documented default."])
    build(index)
    result = service.create_task(request)
    assert result["status"] == "completed", result
    with engine.transaction() as conn:
        rows = conn.execute(
            "SELECT stage,request_hash,call_id FROM knowledge.memory_usage_events "
            "WHERE memory_id=%s ORDER BY usage_id",
            (mid,),
        ).fetchall()
        assert rows[0]["stage"] == "retrieved"
        assert [r["stage"] for r in rows[1:]] == ["context_injected"] * len(model.requests)
        assert all(r["call_id"] and r["request_hash"] for r in rows[1:])


def test_coding_step_has_evidence_even_when_task_level_verdict_is_success(
    engine, settings, tmp_path, monkeypatch, request
):
    import json

    import test_mi2_admission as ledger

    from mgar_v3.harness.service import CodingTaskRequest, DeterministicCodingModel
    from mgar_v3.memory import jobs, usage
    from mgar_v3.memory.coding import MESSAGE_NAME

    send_fixture = request.getfixturevalue("transport")

    class Model:
        inner = DeterministicCodingModel(
            task_kind="inspect", target_path="README.md", old_text="", new_text="", test_argv=()
        )

        def complete(self, request, cancellation):
            response = self.inner.complete(request, cancellation)
            if not response.tool_calls:
                return response
            refs = next(m for m in request.messages if m.name == MESSAGE_NAME)
            claim = {
                "memory_id": json.loads(refs.content)["records"][0]["memory_id"],
                "tool_call_id": response.tool_calls[0].call_id,
            }
            return response.model_copy(update={"text": json.dumps({"memory_adoptions": [claim]})})

    monkeypatch.setattr("mgar_v3.rag.bge.BGEClient", lambda _: Encoder())
    service = _service(engine, settings, Model())
    project_root = tmp_path / "project"
    project_root.mkdir()
    (project_root / "README.md").write_text("This version dropped the documented setting.\n")
    project = service.register_project(str(project_root))
    scoped = settings.model_copy(update={"repository": project["repository"]})
    monkeypatch.setattr(ledger, "COMMIT", project["base_commit"])
    origin = ledger._run(scoped, "locate previously documented setting")
    ledger._read(scoped, origin, "README.md")
    ledger._verdict(scoped, origin)
    assert jobs.process_one(scoped, send=send_fixture(lambda env: [ledger._proposal(env)]))
    with jobs.connect(scoped) as conn:
        episode = conn.execute(
            "SELECT memory_id FROM knowledge.memory_strategy_origins"
        ).fetchone()["memory_id"]
    build(IndexService(scoped, engine=engine))
    settings.memory_intelligence_enabled = True
    task = service.create_task(
        CodingTaskRequest(
            project_id=project["project_id"],
            objective="See if the current README still declares this setting.",
            task_kind="inspect",
            target_path="README.md",
        )
    )
    assert task["status"] == "completed", task
    with jobs.connect(scoped) as conn:
        event = conn.execute(
            "SELECT * FROM knowledge.memory_source_events WHERE source_type='coding'"
        ).fetchone()
        assert event and event["outcome"] == "success"
    from mgar_v3.memory.maintenance import recover_batch

    result = recover_batch(engine, scoped.model_copy(update={"memory_intelligence_enabled": True}))
    assert result["status"] == "ready", result
    with jobs.connect(scoped) as conn:
        stages = conn.execute(
            "SELECT stage,outcome,harness_action_id FROM knowledge.memory_usage_events "
            "WHERE run_id=%s AND memory_id=%s ORDER BY usage_id",
            (event["run_id"], episode),
        ).fetchall()
        job = conn.execute(
            "SELECT status,reason FROM knowledge.memory_jobs WHERE source_event_id=%s",
            (event["source_event_id"],),
        ).fetchone()
        assert job["status"] == "completed", job
    assert {e["stage"] for e in stages} == {
        "retrieved",
        "context_injected",
        "application_claimed",
        "application_verified",
        "outcome_recorded",
    }, stages
    assert stages[-1]["outcome"] == "failure"
    assert stages[-1]["harness_action_id"] == stages[-2]["harness_action_id"]
    assert usage.lineage(scoped, episode)["verified_reuse_successes"] == 0
    assert usage.lineage(scoped, episode)["counterevidence_count"] == 1


def test_revoked_coding_note_is_removed_before_dispatch(engine, settings, tmp_path, monkeypatch):
    from mgar_v3.domain import digest
    from mgar_v3.memory.coding import MESSAGE_NAME

    settings.memory_intelligence_enabled = True
    monkeypatch.setattr("mgar_v3.rag.bge.BGEClient", lambda _: Encoder())
    class RecordingModel(_CountingModel):
        def complete(self, req, cancellation):
            delivered.append(req)
            return super().complete(req, cancellation)

    delivered = []
    model = RecordingModel()
    mid = None
    removed = []

    def revoke(stage, payload):
        if stage != "model_before_dispatch" or removed:
            return
        with engine.transaction() as conn:
            op = conn.execute(
                "SELECT intent FROM app.harness_operations WHERE operation_id=%s",
                (payload["operation_id"],),
            ).fetchone()
            assert any(m["name"] == MESSAGE_NAME for m in op["intent"]["messages"])
            conn.execute(
                "UPDATE knowledge.memory_records SET status='stale',stale_at=now(),"
                "stale_reason='source changed before dispatch' WHERE memory_id=%s", (mid,),
            )
            removed.append(payload["operation_id"])

    service = _service(engine, settings, model, revoke)
    request = _request(service, tmp_path)
    repo = service.list_projects()[0]["repository"]
    index = IndexService(settings.model_copy(update={"repository": repo}), engine=engine)
    (mid,) = seed(index, ["Inspect source.py with the repository documentation."])
    build(index)
    result = service.create_task(request)
    assert result["status"] == "completed", result
    assert removed and model.requests
    assert all(m.name != MESSAGE_NAME for req in delivered for m in req.messages)
    with engine.transaction() as conn:
        op = conn.execute(
            "SELECT intent,dispatched_request_hash FROM app.harness_operations WHERE "
            "operation_id=%s", (removed[0],),
        ).fetchone()
        assert op["dispatched_request_hash"] == digest(op["intent"])
        assert not conn.execute(
            "SELECT 1 FROM knowledge.memory_usage_events WHERE memory_id=%s "
            "AND stage='context_injected'", (mid,),
        ).fetchone()
