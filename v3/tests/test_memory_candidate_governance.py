import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_mi2_admission import FACT, _read, _run, _verdict, transport  # noqa: F401

from mgar_v3.api import create_app
from mgar_v3.domain import DomainError
from mgar_v3.memory import extraction, jobs
from mgar_v3.memory.intelligence import SCOPE, MemoryIntelligence
from mgar_v3.memory.intelligence_models import ReviewBinding, ReviewInput
from mgar_v3.web_access import LoginInput, WebAccounts

PREFIX = "/api/v3/memory-intelligence"
ORIGIN = "http://127.0.0.1:18080"


def source(settings, text=FACT):
    rid = _run(settings, "verify a pinned build document")
    _verdict(settings, rid, text=text)
    with jobs.connect(settings) as conn:
        row = conn.execute(
            "SELECT source_event_id FROM knowledge.memory_source_events WHERE run_id=%s", (rid,)
        ).fetchone()
    return rid, row["source_event_id"]


def proposed(text, subject="runtime", kind="semantic"):
    fields = {
        "proposed_kind": kind,
        "subject_key": subject,
        "summary": text,
        "outcome": "success",
        "facts": [{"claim": text, "quote": text, "source_ref": "report"}],
    }
    if kind == "semantic":
        fields["triple"] = {
            "subject": "runtime",
            "predicate": "is",
            "object_value": text.split()[-1].rstrip("."),
        }
    return extraction.Proposal.model_validate(fields)


def binding(row):
    return {
        **{
            k: row[k]
            for k in ("candidate_digest", "revision", "source_fingerprint", "predecessor_id")
        },
        "scope": {k: row[k] for k in SCOPE},
    }


def owners(engine):
    accounts = WebAccounts(engine)
    owner = accounts.create_owner(
        LoginInput(username="reviewer", password="local-only-owner-fixture")
    )
    token = accounts.issue_session(owner)
    return token, accounts.session(token).csrf_token


def test_host_facts_automatic_and_replayed_source_has_one_formal(settings, engine):
    _, sid = source(settings)
    svc = MemoryIntelligence(engine, settings)
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(lambda _: svc.extract(sid)[0], range(2)))
    assert result[0]["status"] == "accepted" and result[0]["risk"] == "low"
    assert result[0]["formal_id"] == result[1]["formal_id"]
    with engine.transaction() as conn:
        assert conn.execute("SELECT count(*) n FROM knowledge.memory_records").fetchone()["n"] == 1
        assert not conn.execute("SELECT 1 FROM knowledge.memory_model_calls").fetchone()
        assert conn.execute("SELECT 1 FROM knowledge.memory_index_changes").fetchone()


def test_review_browser_authority_exact_binding_and_lifecycle(settings, engine):
    _, sid = source(settings, "runtime is 3.12")
    cfg = settings.model_copy(update={"memory_intelligence_enabled": True})
    with TestClient(
        create_app(cfg, engine, run_background=False), base_url=ORIGIN, client=("127.0.0.1", 41701)
    ) as web:
        token = {"X-MGAR-Token": settings.local_token.get_secret_value()}
        body = {
            "source_event_id": str(sid),
            "idempotency_key": "r1",
            "proposal": proposed("runtime is 3.12").model_dump(),
        }
        created = web.post(PREFIX + "/candidates", headers=token, json=body)
        assert created.status_code == 200, created.text
        row = created.json()
        assert row["status"] == "awaiting_approval" and not row["formal_id"]
        review = PREFIX + "/candidates/" + row["candidate_id"] + "/review"
        payload = {**binding(row), "decision": "approve", "reason": "Compared the pinned report."}
        assert web.post(review, headers=token, json=payload).status_code == 401
        assert (
            web.get(
                PREFIX + "/candidates/" + row["candidate_id"] + "?repository=other/example",
                headers=token,
            ).status_code
            == 404
        )
        accounts = web.app.state.web_accounts
        oid = accounts.create_owner(
            LoginInput(username="scopeowner", password="fixture-password-for-owner")
        )
        member = accounts.create_member(
            LoginInput(username="scopemember", password="fixture-password-for-member")
        )

        def session(user):
            cookie = accounts.issue_session(user)
            web.cookies.set("reposage_session", cookie)
            return {"Origin": ORIGIN, "X-CSRF-Token": accounts.session(cookie).csrf_token}

        assert web.post(review, headers=session(member), json=payload).status_code == 403
        human = session(oid)
        assert web.post(review, headers={"Origin": ORIGIN}, json=payload).status_code == 403
        assert (
            web.post(
                review, headers={**human, "Origin": "https://another.invalid"}, json=payload
            ).status_code
            == 403
        )
        for bad in (
            {"candidate_digest": "0" * 64},
            {"revision": row["revision"] + 1},
            {"predecessor_id": str(uuid4())},
            {"source_fingerprint": "0" * 64},
            {"scope": {**payload["scope"], "execution_mode": "live"}},
        ):
            assert web.post(review, headers=human, json={**payload, **bad}).status_code == 409
        signed = web.post(review, headers=human, json=payload)
        assert signed.status_code == 200, signed.text
        stored = signed.json()
        assert stored["status"] == "accepted" and stored["formal_id"]
        ids = web.get("/api/v3/memory/status", headers=token).json()["recent_candidates"]
        assert any(c["candidate_id"] == row["candidate_id"] for c in ids)
        record = web.get("/api/v3/memory/records/" + stored["formal_id"], headers=token).json()
        assert record["source"]["source_event_id"] == str(sid)
        revocation = {"reason": "Owner-only correction"}
        assert (
            web.post(
                "/api/v3/memory/records/" + stored["formal_id"] + "/revoke",
                headers=token,
                json=revocation,
            ).status_code
            == 403
        )
        web.cookies.clear()
        assert (
            web.post(
                "/api/v3/memory/sources/" + str(sid) + "/revoke",
                headers={**token, "Origin": ORIGIN},
                json=revocation,
            ).status_code
            == 403
        )
        human = session(oid)
        assert web.post(review, headers=human, json=payload).status_code == 409
        path = PREFIX + "/memories/" + stored["formal_id"] + "/lifecycle"
        revoked = web.post(
            path,
            headers=human,
            json={"expected_status": "active", "operation": "revoke", "reason": "Policy revised."},
        )
        assert revoked.json()["status"] == "revoked"
        assert web.get("/memory-intelligence/review", headers=human).status_code == 200
        with engine.transaction() as conn:
            assert not conn.execute(
                "SELECT 1 FROM knowledge.memory_index_sources WHERE memory_id=%s",
                (stored["formal_id"],),
            ).fetchone()
            assert (
                conn.execute("SELECT reviewer_id FROM knowledge.memory_reviews").fetchone()[
                    "reviewer_id"
                ]
                == oid
            )


def test_conflict_retains_old_version_until_exact_successor_is_committed(
    settings, engine, monkeypatch
):
    svc = MemoryIntelligence(engine, settings)
    cookie, csrf = owners(engine)

    def approve(row):
        return svc.review(
            row["candidate_id"],
            ReviewInput(**binding(row), decision="approve", reason="Verified source."),
            cookie=cookie,
            csrf=csrf,
        )

    def candidate(text):
        _, sid = source(settings, text)
        return svc.propose(sid, proposed(text), "fact")

    first = approve(candidate("runtime is 3.12"))
    changed = candidate("runtime is 3.13")
    assert changed["status"] == "conflict" and changed["predecessor_id"] == first["formal_id"]
    with monkeypatch.context() as patch:
        patch.setattr(
            svc.store, "_insert", lambda *args: (_ for _ in ()).throw(OSError("injected"))
        )
        with pytest.raises(IOError):
            approve(changed)
    with engine.transaction() as conn:
        assert (
            conn.execute(
                "SELECT status FROM knowledge.memory_records WHERE memory_id=%s",
                (first["formal_id"],),
            ).fetchone()["status"]
            == "active"
        )
    second = approve(changed)
    with engine.transaction() as conn:
        assert (
            conn.execute(
                "SELECT superseded_by FROM knowledge.memory_records WHERE memory_id=%s",
                (first["formal_id"],),
            ).fetchone()["superseded_by"]
            == second["formal_id"]
        )


def test_invalid_receipts_secrets_and_changed_epochs_cannot_be_approved(settings, engine):
    rid, sid = source(settings, "runtime is 3.12")
    svc = MemoryIntelligence(engine, settings)
    cookie, csrf = owners(engine)
    for text in ("runtime is invented", "runtime is ghp_" + "x" * 33):
        invalid = svc.propose(sid, proposed(text), str(uuid4()))
        assert invalid["status"] == "rejected" and invalid["payload"] == {"withheld": True}
        with pytest.raises(DomainError):
            svc.review(
                invalid["candidate_id"],
                ReviewInput(**binding(invalid), decision="approve", reason="checked"),
                cookie=cookie,
                csrf=csrf,
            )
    good = svc.propose(sid, proposed("runtime is 3.12"), "same")
    with pytest.raises(DomainError, match="another proposal"):
        svc.propose(sid, proposed("runtime is bad"), "same")
    with engine.transaction() as conn:
        conn.execute(
            "UPDATE app.runs SET execution_epoch=execution_epoch+1 WHERE run_id=%s", (rid,)
        )
    with pytest.raises(DomainError, match="terminal run"):
        svc.review(
            good["candidate_id"],
            ReviewInput(**binding(good), decision="approve", reason="checked"),
            cookie=cookie,
            csrf=csrf,
        )
    assert not engine.connection.execute("SELECT 1 FROM knowledge.memory_records").fetchone()


def test_controlled_model_once_then_review_and_unknown_usage_fails_closed(
    settings, engine, request
):
    stub = request.getfixturevalue("transport")
    _, sid = source(settings, "runtime is 3.12")
    svc = MemoryIntelligence(engine, settings)
    response = stub(lambda env: [proposed("runtime is 3.12").model_dump()])
    first = svc.extract(sid, send=response)[0]
    assert first["risk"] == "high" and first["status"] == "awaiting_approval"
    again = svc.extract(sid, send=lambda *_: pytest.fail("known result redispatched"))
    assert again[0]["candidate_id"] == first["candidate_id"]
    _, unknown = source(settings, "runtime is 3.13")

    def lost(*args):
        raise TimeoutError

    with pytest.raises(DomainError, match="unknown"):
        svc.extract(unknown, send=lost)
    with pytest.raises(DomainError, match="Reconcile"):
        svc.extract(unknown, send=lambda *_: pytest.fail("unknown result redispatched"))
    with engine.transaction() as conn:
        rows = conn.execute(
            "SELECT state,actual_micros,usage FROM knowledge.memory_model_calls ORDER BY created_at"
        ).fetchall()
        assert rows[0]["state"] == "known" and rows[1] == {
            "state": "unknown",
            "actual_micros": None,
            "usage": None,
        }


def test_strict_model_json_and_ephemeral_working(settings, engine):
    _, sid = source(settings, "runtime is 3.12")
    svc = MemoryIntelligence(engine, settings)
    for content in (
        '{"schema_version":"memory-extraction-v2","source_event_hash":"'
        + "0" * 64
        + '","candidates":[],"candidates":[]}',
        json.dumps(
            {
                "schema_version": "memory-extraction-v2",
                "source_event_hash": "0" * 64,
                "candidates": [{}] * 9,
            }
        ),
        "x" * 32769,
    ):
        with pytest.raises(DomainError):
            extraction.parse_reply(content, "0" * 64)
    p = proposed("runtime is 3.12", kind="working")
    assert svc.propose(sid, p, "working") == {"status": "ephemeral", "kind": "working"}
    with engine.transaction() as conn:
        assert not conn.execute("SELECT 1 FROM knowledge.review_candidates").fetchone()


def test_reviewed_duplicate_scoped_support_and_last_source_revocation(settings, engine):
    svc = MemoryIntelligence(engine, settings)
    cookie, csrf = owners(engine)
    ids = []
    for i in range(2):
        _, sid = source(settings, "runtime is 3.12")
        ids.append(sid)
        row = svc.propose(sid, proposed("runtime is 3.12"), f"evidence-{i}")
        assert row["status"] == "awaiting_approval" and row["formal_id"] is None
        approved = svc.review(
            row["candidate_id"],
            ReviewInput(**binding(row), decision="approve", reason="Matched"),
            cookie=cookie,
            csrf=csrf,
        )
        if i == 0:
            assert approved["status"] == "accepted"
            formal = approved["formal_id"]
        else:
            assert approved["status"] == "duplicate" and approved["formal_id"] == formal
    with engine.transaction() as conn:
        assert conn.execute("SELECT count(*) n FROM knowledge.memory_records").fetchone()["n"] == 1
        for sid, expected in zip(ids, ["active", "revoked"], strict=True):
            conn.execute(
                "INSERT INTO "
                "knowledge.memory_source_revocations(source_event_id,reason) VALUES(%s,'changed')",
                (sid,),
            )
            assert (
                conn.execute("SELECT status FROM knowledge.memory_records").fetchone()["status"]
                == expected
            )


def test_expired_candidate_requires_fresh_binding_and_owner_can_reject(settings, engine):
    svc = MemoryIntelligence(engine, settings)
    cookie, csrf = owners(engine)
    _, sid = source(settings, "runtime is 3.12")
    row = svc.propose(sid, proposed("runtime is 3.12"), "snapshot")
    old = ReviewInput(**binding(row), decision="approve", reason="Earlier view")
    with engine.transaction() as conn:
        conn.execute("UPDATE knowledge.review_candidates SET expires_at=now()-interval '1 second'")
    with pytest.raises(DomainError, match="Refresh"):
        svc.review(row["candidate_id"], old, cookie=cookie, csrf=csrf)
    current = svc.reconsider(
        row["candidate_id"], ReviewBinding(**binding(row)), cookie=cookie, csrf=csrf
    )
    assert current["revision"] == row["revision"] + 1
    with pytest.raises(DomainError, match="Refresh"):
        svc.review(row["candidate_id"], old, cookie=cookie, csrf=csrf)
    rejected = svc.review(
        row["candidate_id"],
        ReviewInput(**binding(current), decision="reject", reason="Obsolete"),
        cookie=cookie,
        csrf=csrf,
    )
    assert rejected["status"] == "rejected" and rejected["formal_id"] is None


def test_cancel_during_controlled_completion_settles_usage_without_candidate(
    settings, engine, request
):
    rid, sid = source(settings, "runtime is 3.12")
    svc = MemoryIntelligence(engine, settings)
    stub = request.getfixturevalue("transport")(
        lambda env: [proposed("runtime is 3.12").model_dump()]
    )

    def cancel_then_reply(cfg, body):
        with engine.transaction() as conn:
            conn.execute(
                "UPDATE app.runs SET execution_epoch=execution_epoch+1 WHERE run_id=%s", (rid,)
            )
        return stub(cfg, body)

    with pytest.raises(DomainError, match="terminal run"):
        svc.extract(sid, send=cancel_then_reply)
    with engine.transaction() as conn:
        assert not conn.execute("SELECT 1 FROM knowledge.review_candidates").fetchone()
        assert (
            conn.execute("SELECT state FROM knowledge.memory_model_calls").fetchone()["state"]
            == "known"
        )


def test_mixed_evidence_run_is_denied_before_cas_or_candidate(settings, engine):
    svc = MemoryIntelligence(engine, settings)
    root, sid = source(settings, FACT)
    another = _run(settings, "other document")
    _read(settings, another, "README.md")
    with engine.transaction() as conn:
        conn.execute(
            "UPDATE app.repo_analysis_claims SET run_id=%s WHERE run_id=%s", (root, another)
        )
    with pytest.raises(DomainError, match="Tool origin"):
        svc.extract(sid)
    assert not engine.connection.execute("SELECT 1 FROM knowledge.review_candidates").fetchone()


def test_host_extract_keeps_actual_pinned_quote_and_evidence_id(settings, engine):
    svc = MemoryIntelligence(engine, settings)
    rid = _run(settings, "record inspected compatibility documentation")
    _read(settings, rid, "README.md")
    _verdict(settings, rid)
    with engine.transaction() as conn:
        sid = conn.execute(
            "SELECT source_event_id FROM knowledge.memory_source_events WHERE run_id=%s", (rid,)
        ).fetchone()["source_event_id"]
    saved = svc.extract(sid)[0]
    assert saved["status"] == "accepted" and saved["risk"] == "low"
    record = svc.store.get(saved["formal_id"])
    assert len(record.evidence_ids) == 1 and record.verification_status == "supported"
    assert FACT.encode() in engine.artifacts.read(record.summary_hash)
    references = {fact["source_ref"] for fact in saved["payload"]["facts"]}
    assert references == {"task_context", "host_status", "evidence:" + str(record.evidence_ids[0])}
    assert b"document" in engine.artifacts.read(record.summary_hash)


def test_general_host_compares_task_revision_deliverables_and_verified_receipt(settings, engine):
    from test_general_agent_ga01 import outcome_for, spec

    from mgar_v3.general_agent.contracts import TaskPlan

    store = engine.general_tasks
    task = store.create(settings.project_id, None, uuid4(), spec())
    store.save_plan(
        task.task_id, 1, 1, TaskPlan(task_revision=1, steps=("Read source", "Check output"))
    )
    store.transition(task.task_id, 1, 2, "running")
    current = store.transition(task.task_id, 1, 3, "verifying")
    outcome = outcome_for(engine, current)
    done = store.finish(task.task_id, 1, current.version, outcome)
    with engine.transaction() as conn:
        sid = conn.execute(
            "SELECT source_event_id FROM knowledge.memory_source_events "
            "WHERE source_type='general' AND envelope->>'task_id'=%s",
            (str(done.task_id),),
        ).fetchone()["source_event_id"]
    svc = MemoryIntelligence(engine, settings)
    row = svc.extract(sid)[0]
    assert row["kind"] == "episodic" and row["execution_mode"] == "host"
    assert row["observation"]["receipts"][0]["receipt_sha256"] == outcome.evidence[0].receipt_sha256
    engine.artifacts.path(outcome.evidence[0].receipt_sha256).write_bytes(b"corrupt fixture")
    with pytest.raises(DomainError):
        svc.extract(sid)
    assert len(svc.listing()) == 1


def test_governed_adoption_origin_counts_verified_reuse_without_legacy_promotion(settings, engine):
    from test_mi2_admission import _dispatch

    from mgar_v3.memory import usage

    svc = MemoryIntelligence(engine, settings)
    path = "README.md"
    rid = _run(settings, "document original supported build runtime")
    _read(settings, rid, path)
    _verdict(settings, rid)
    with engine.transaction() as conn:
        source_id = conn.execute(
            "SELECT source_event_id FROM knowledge.memory_source_events WHERE run_id=%s", (rid,)
        ).fetchone()["source_event_id"]
    mid = svc.extract(source_id)[0]["formal_id"]
    assert usage.lineage(settings, mid)["independent_successes"] == 1
    for i in range(2):
        other = _run(settings, f"review documentation for separate compatibility case {i}")
        _dispatch(settings, other, mid, path, engine)
        _read(settings, other, path)
        _verdict(settings, other)
        with engine.transaction() as conn:
            usage.assess_actions(conn, other, engine.artifacts)
            usage.schedule_promotions(conn, settings, other)
    lineage = usage.lineage(settings, mid)
    assert lineage["verified_reuse_successes"] == 2 and lineage["independent_successes"] == 3
    mismatched = _run(settings, "different execution mode")
    with engine.transaction() as conn:
        conn.execute(
            "UPDATE app.repo_analysis_runs SET execution_mode='live' WHERE run_id=%s", (mismatched,)
        )
        conn.execute("UPDATE app.runs SET execution_mode='live' WHERE run_id=%s", (mismatched,))
        assert usage._readable(conn, usage.run_scope(conn, mismatched), mid) is None
        assert not conn.execute(
            "SELECT 1 FROM knowledge.memory_jobs WHERE job_type='promote'"
        ).fetchone()
        assert not conn.execute("SELECT 1 FROM knowledge.memory_active_procedures").fetchone()


def test_managed_source_requires_owner_before_first_candidate(settings, engine):
    _, sid = source(settings)
    settings.memory_intelligence_enabled = True
    with TestClient(
        create_app(settings, engine, run_background=False),
        base_url=ORIGIN,
        client=("127.0.0.1", 46581),
    ) as client:
        endpoint = f"/api/v3/memory/sources/{sid}/revoke"
        body = {"reason": "Source no longer applicable"}
        token = {"X-MGAR-Token": settings.local_token.get_secret_value(), "Origin": ORIGIN}
        assert client.post(endpoint, headers=token, json=body).status_code == 403
        with engine.transaction() as conn:
            assert not conn.execute("SELECT 1 FROM knowledge.review_candidates").fetchone()
            assert not conn.execute("SELECT 1 FROM knowledge.memory_source_revocations").fetchone()
        cookie, csrf = owners(engine)
        client.cookies.set("reposage_session", cookie)
        assert (
            client.post(
                endpoint, headers={"Origin": ORIGIN, "X-CSRF-Token": csrf}, json=body
            ).status_code
            == 200
        )
