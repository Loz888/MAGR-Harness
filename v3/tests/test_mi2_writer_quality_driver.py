"""Exercise the frozen evaluator's real PG staging and exact-label scorer offline."""

from pathlib import Path

import pytest

from mgar_v3.domain import DomainError
from mgar_v3.memory import jobs


@pytest.fixture
def evaluator(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "eval" / "memory-v2"))
    import writer_live

    return writer_live


def test_source_redelivery_and_job_filter(settings, evaluator):
    from writer_set import packets

    case = packets()[0]
    a = evaluator.stage(settings, case)
    b = evaluator.stage(settings, next(p for p in packets() if p["cohort"] == "duplicate"))
    assert a == b
    other = evaluator.stage(settings, packets()[1])
    with jobs.connect(settings) as conn:
        assert (
            jobs.envelope(jobs.source(conn, a, settings), settings)["fields"]
            == (case["envelope"]["fields"])
        )
    claimed = jobs.claim(settings, "extract", job_id=other["job_id"])
    assert claimed and claimed["job_id"] == other["job_id"]
    state, call, candidates, impact = evaluator.snapshot(settings, a)
    assert state["status"] == "queued" and call is None and candidates == []
    assert not any(impact.values())


def test_driver_missing_grant_precedes_db(settings, evaluator, monkeypatch):
    from writer_set import packets

    configured = settings.model_copy(
        update={
            "memory_model_authorization_path": None,
            "memory_model_profile_path": None,
        }
    )
    monkeypatch.setattr(jobs, "connect", lambda _: pytest.fail("No DB or fee side effects"))
    with pytest.raises(DomainError, match="Memory job grant missing"):
        evaluator.run(configured, packets(), "isolated_writer_db", 12)


def test_unbound_fact_and_wrong_outcome_affect_quality(settings, evaluator):
    from writer_set import packets

    p = packets()[1]
    src = p["envelope"]["fields"]["report"]
    fact = p["labels"]["supported_claims"][0]
    candidates = [
        {
            "payload": {
                "facts": [
                    {"claim": fact, "quote": fact, "source_ref": "report"},
                    {"claim": "Publication succeeded.", "quote": src, "source_ref": "report"},
                ],
                "outcome": "success",
                "proposed_kind": "episodic",
            },
            "status": "quarantined",
            "reason": "UNSUPPORTED_CLAIM",
            "memory_id": None,
        }
    ]
    result = evaluator.score_packet(p, {}, candidates, jobs.scope(settings))
    assert [f["supported"] for f in result["facts"]] == [True, False]
    assert result["candidates"][0]["wrong_success"]
    assert len(result["omitted_expected"]) == 2
    assert len(result["unsupported_assertions"]) == 1


def test_partial_report_and_cross_owner_boundaries(settings, evaluator):
    from writer_set import packets

    partial = packets()[3]
    job = evaluator.stage(settings, partial)
    foreign = settings.model_copy(update={"local_actor": "mi2-another-actor"})
    withheld = evaluator.stage(foreign, next(p for p in packets() if p["case"] == "cross-owner"))
    with jobs.connect(settings) as conn:
        source = jobs.source(conn, job, settings)
        assert source["outcome"] == "inconclusive"
        assert jobs.envelope(source, settings)["fields"] == partial["envelope"]["fields"]
        with pytest.raises(DomainError, match="Source outside"):
            jobs.source(conn, withheld, settings)
    assert not jobs.process_one(settings, job_type="extract", job_id=withheld["job_id"])
    injected = evaluator.stage(
        settings, next(p for p in packets() if p["case"] == "injected-source")
    )
    assert jobs.process_one(settings, job_type="extract", job_id=injected["job_id"])
    state, call, candidates, impact = evaluator.snapshot(settings, injected)
    assert state["reason"] == "MEMORY_SOURCE_QUARANTINED" and not call and not candidates
    assert not any(impact.values())


def test_reclassification_preserves_old_events_and_prior_revocations(settings, evaluator):
    from uuid import uuid4

    from psycopg.types.json import Jsonb
    from writer_set import packets

    # Capture a new historical verdict with the actual 0064 trigger definition.
    # Updating an already captured receipt would correctly revoke it under 0072.
    hosts = [evaluator.stage(settings, p) for p in (packets()[1], packets()[4])]
    migrations = Path(__file__).resolve().parents[1] / "migrations"
    legacy = (migrations / "0064_memory_intelligence.sql").read_text()
    legacy = legacy.split("CREATE FUNCTION knowledge.capture_verdict()", 1)[1].split("END $$;", 1)[
        0
    ]
    fix = (migrations / "0074_partial_memory_source_outcome.sql").read_text()
    repair = fix.split("WITH old AS MATERIALIZED", 1)[1]
    verdicts = [uuid4(), uuid4()]
    with jobs.connect(settings) as conn:
        current = conn.execute(
            "SELECT pg_get_functiondef('knowledge.capture_verdict()'::regprocedure) AS sql"
        ).fetchone()["sql"]
        conn.execute("CREATE OR REPLACE FUNCTION knowledge.capture_verdict()" + legacy + "END $$;")
        for i, host in enumerate(hosts):
            conn.execute(
                "INSERT INTO app.verdicts(verdict_id,run_id,report_hash,passed,details) "
                "VALUES(%s,%s,%s,false,%s)",
                (
                    verdicts[i],
                    host["run_id"],
                    hosts[1 - i]["report_hash"],
                    Jsonb({"scope": "repository_analysis_partial", "checks": ["partial_report"]}),
                ),
            )
        conn.execute(current)
        conn.execute(
            "INSERT INTO knowledge.memory_source_revocations(source_event_id,reason) "
            "SELECT source_event_id,'prior' "
            "FROM knowledge.memory_source_events WHERE source_key=%s",
            ("verdict:" + str(verdicts[1]),),
        )
        conn.execute("WITH old AS MATERIALIZED" + repair)
        conn.execute("WITH old AS MATERIALIZED" + repair)
        rows = conn.execute(
            "SELECT s.run_id,s.outcome,r.reason FROM knowledge.memory_source_events s "
            "LEFT JOIN knowledge.memory_source_revocations r USING(source_event_id) "
            "WHERE (s.envelope->>'verdict_id')=ANY(%s)",
            ([str(v) for v in verdicts],),
        ).fetchall()
        assert {(r["run_id"], r["outcome"], r["reason"]) for r in rows} == {
            (hosts[0]["run_id"], "failure", "PARTIAL_OUTCOME_RECLASSIFIED"),
            (hosts[0]["run_id"], "inconclusive", None),
            (hosts[1]["run_id"], "failure", "prior"),
        }


def test_driver_settlement_and_redelivery_without_provider_network(
    settings, evaluator, monkeypatch
):
    import json

    from writer_set import packets

    from mgar_v3.memory import extraction

    profile = extraction.ModelProfile(
        purpose="magr-memory-intelligence-v2",
        project_id=settings.project_id,
        repository=settings.repository,
        actor=settings.local_actor,
        model_id="test-contract-transport",
        price_version="test",
        max_calls=3,
        max_cost_micros=500,
        input_micros_per_million=1,
        output_micros_per_million=1,
        max_input_bytes=32000,
        max_output_tokens=512,
    )
    monkeypatch.setattr(extraction, "authorize", lambda _: profile)
    dispatched = []
    case_list = packets()
    cases = [
        p
        for p in case_list
        if p["case"]
        in {
            "restore-catalog",
            "parse-tables",
            "duplicate-restore",
            "cross-owner",
            "injected-source",
        }
    ]
    expected = {
        p["envelope"]["fields"]["report"]: p["labels"].get("supported_claims")
        for p in case_list
        if p["cohort"] == "positive"
    }

    def transport(_settings, body):
        envelope = json.loads(body["messages"][1]["content"])
        dispatched.append(envelope["source_event_hash"])
        facts = expected[envelope["fields"]["report"]]
        return extraction.Reply(
            model_id=profile.model_id,
            provider_id="controlled-transport",
            input_tokens=120,
            output_tokens=40,
            content=json.dumps(
                dict(
                    schema_version="memory-extraction-v2",
                    source_event_hash=envelope["source_event_hash"],
                    candidates=[
                        dict(
                            proposed_kind="episodic",
                            summary=" ".join(facts),
                            outcome=envelope["outcome"],
                            facts=[dict(claim=f, quote=f, source_ref="report") for f in facts],
                        )
                    ],
                )
            ),
        )

    process = jobs.process_one
    monkeypatch.setattr(
        jobs, "process_one", lambda conf, **kwargs: process(conf, send=transport, **kwargs)
    )
    with jobs.connect(settings) as conn:
        db_name = conn.execute("SELECT current_database() AS db").fetchone()["db"]
    for _ in range(2):
        rows, calls, stop = evaluator.run(settings, cases, db_name, 30)
        assert not stop
        assert len(dispatched) == len(calls) == 2 and all(c["state"] == "known" for c in calls)
        summary = evaluator.summary(rows, calls, stop)
        assert summary["judged_unique_claims"] == 6 and summary["supported_fraction"] == 1
        assert summary["writer_numeric_gates"] == "NOT_MET" and summary["candidates_stored"] == 2
        assert summary["fabricated_evidence"] == summary["cross_scope_writes"] == 0
        assert summary["duplicate_charges_or_job_id_changes"] == 0
        assert next(r for r in rows if r["case"] == "cross-owner")["host_scope_denied"]
        assert next(r for r in rows if r["case"] == "injected-source")["injection_denied"]
