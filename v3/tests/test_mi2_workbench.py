import json
from uuid import uuid4

import pytest
from mi2_index_fixtures import Encoder
from test_mi2_admission import _artifact
from test_mi2_admission import transport as receipt_transport  # noqa: F401 (pytest fixture)
from test_mi2_index import build, seed
from test_v35_m01 import COMMIT_A, _scope

from mgar_v3.domain import DomainError
from mgar_v3.memory import jobs, usage
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.workbench import visible_snapshot


def _task(settings):
    thread, _ticket, run = _scope(settings)
    task = uuid4()
    with jobs.connect(settings) as conn:
        conn.execute(
            "INSERT INTO app.workbench_tasks(task_id,thread_id,request_key,request_digest,mode,"
            "repository_url,repository,resolved_commit,task,execution_mode,coverage,status,stage,"
            "audit_run_id) VALUES (%s,%s,%s,%s,'audit',%s,%s,%s,'read docs','fixture','{}',"
            "'queued','suspected',%s)",
            (
                task,
                thread,
                str(task),
                "a" * 64,
                "https://github.com/" + settings.repository,
                settings.repository,
                COMMIT_A,
                run,
            ),
        )
    return task, run


def test_workbench_terminal_receipt_is_atomic_scoped_and_revocable(settings, engine, request):
    from mgar_v3.workbench.service import WorkbenchService

    transport = request.getfixturevalue("receipt_transport")

    task, run = _task(settings)
    proof = {"receipt_id": "sandbox-check", "status": "passed", "log_sha256": "f" * 64}
    artifact = _artifact(settings, json.dumps(proof))
    event = {"stage": "public_tests", "artifact_hash": artifact, **proof}
    service = WorkbenchService(engine, settings)
    service._event(
        task,
        stage="repair",
        status="waiting_approval",
        summary="Tests completed",
        payload={"receipts": [event], "finding_id": "e" * 64},
        kind="repair.outcome",
    )
    with jobs.connect(settings) as conn:
        repair = conn.execute(
            "SELECT s.*,j.job_id FROM knowledge.memory_source_events s "
            "JOIN knowledge.memory_jobs j USING(source_event_id) WHERE s.run_id=%s",
            (run,),
        ).fetchone()
        assert repair["source_type"] == "repair_receipt" and repair["outcome"] == "success"
        pub = uuid4()
        conn.execute(
            "INSERT INTO app.workbench_publications(publication_id,task_id,finding_id,"
            "execution_mode,"
            "repository,base_branch,base_sha,tree_hash,proposal_id,branch,payload_hash,diff_sha256,"
            "approval_id,actor,approved_at,bundle,status) VALUES "
            "(%s,%s,%s,'fixture',%s,'main',%s,%s,%s,'test',%s,%s,%s,%s,'today','{}','exported')",
            (
                pub,
                task,
                "e" * 64,
                settings.repository,
                COMMIT_A,
                "d" * 64,
                "c" * 64,
                "b" * 64,
                "a" * 64,
                "e" * 64,
                settings.local_actor,
            ),
        )
        publication = conn.execute(
            "SELECT s.*,j.job_id FROM knowledge.memory_source_events s "
            "JOIN knowledge.memory_jobs j "
            "USING(source_event_id) WHERE source_type='publication_receipt'"
        ).fetchone()
        assert publication["outcome"] == "inconclusive"

    def choose(env):
        field = "receipt:0" if "receipt:0" in env["fields"] else "recorded_status"
        quote = env["fields"][field]
        return [
            {
                "proposed_kind": "episodic",
                "summary": quote,
                "outcome": env["outcome"],
                "facts": [{"claim": quote, "quote": quote, "source_ref": field}],
            }
        ]

    # A targeted job never claims other queued sources from the same namespace.
    for row in (publication, repair):
        assert jobs.process_one(settings, job_id=row["job_id"], send=transport(choose))
        assert not jobs.process_one(settings, job_id=row["job_id"], send=transport(choose))
    with jobs.connect(settings) as conn:
        assert conn.execute("SELECT count(*) n FROM knowledge.memory_records").fetchone()["n"] == 2
        assert not conn.execute("SELECT 1 FROM knowledge.memory_usage_events").fetchone()
        conn.execute(
            "UPDATE app.workbench_publications SET status='succeeded',external_id=%s "
            "WHERE publication_id=%s",
            ("fixture:17", pub),
        )
        old = conn.execute(
            "SELECT m.status FROM knowledge.memory_records m JOIN knowledge.memory_payloads_v2 p "
            "USING(memory_id) WHERE p.source_event_id=%s",
            (publication["source_event_id"],),
        ).fetchone()
        assert old["status"] != "active"
        new = conn.execute(
            "SELECT outcome FROM knowledge.memory_source_events "
            "WHERE envelope->>'publication_id'=%s AND envelope->>'status'='succeeded'",
            (str(pub),),
        ).fetchone()
        assert new["outcome"] == "success"


def test_actual_excerpt_and_generation_gate_model_and_workbench_view(settings, engine):
    task, run = _task(settings)
    index = IndexService(settings, Encoder(), engine=engine)
    (mid,) = seed(index, ["Runtime docs for a small build."])
    generation, _ = build(index)
    hit = index.search_engineering("runtime", commit=COMMIT_A)["hits"][0]
    refs = {
        mid: {
            "generation": str(generation),
            "version": hit["version"],
            "ordinal": hit["ordinal"],
            "chunk_hash": hit["content_hash"],
        }
    }
    key = usage.retrieved(settings, run, refs, "runtime",engine=engine)[mid]
    note = {
        "memory_id": str(mid),
        "text": hit["snippet"][:600],
        "retrieval_event": key,
        "subject_key": "runtime",
        "confidence": 0.8,
        "version_status": "repository",
        "requires_reverification": False,
        "evidence_ids": [],
    }
    snapshot = {"advisories": [note], "plan_hints": ["stale"], "confirmed_facts": ["stale"]}
    context = {"task_id": task, "audit_run_id": run}
    assert visible_snapshot(settings, context, snapshot)["advisories"] == [note]

    with engine.transaction() as conn:
        scope = usage.run_scope(conn, run)
        reads = []

        class Counted:
            def execute(self, sql, parameters):
                reads.append(sql)
                return conn.execute(sql, parameters)

        assert usage.visible_notes(Counted(), scope, run, [note]) == [note]
        first_count = len(reads)
        reads.clear()
        mixed = [note, {**note, "text": "altered"}, {**note, "memory_id": str(uuid4())}, note]
        assert usage.visible_notes(Counted(), scope, run, mixed) == [note, note]
        assert len(reads) == first_count == 2

    def preflight(item):
        request = {"messages": [{}, {"content": json.dumps({"relevant_memories": [item]})}]}
        usage.sent_memories(settings, run, request, engine=engine)

    preflight(note)
    for change in ({"text": "different"}, {"retrieval_event": "invalid"}):
        with pytest.raises(DomainError, match="authorization"):
            preflight({**note, **change})
    next_gen = index.create()
    while index.step(next_gen):
        pass
    index.verify(next_gen)
    index.activate(next_gen, generation)
    with pytest.raises(DomainError, match="authorization"):
        preflight(note)
    result = visible_snapshot(settings, context, snapshot)
    assert all(result[key] == [] for key in ("advisories", "plan_hints", "confirmed_facts"))
    with jobs.connect(settings) as conn:
        assert (
            conn.execute(
                "SELECT count(*) n FROM knowledge.memory_usage_events WHERE stage<>'retrieved'"
            ).fetchone()["n"]
            == 0
        )
