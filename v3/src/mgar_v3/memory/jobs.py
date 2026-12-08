"""Fenced memory extraction with a dedicated model grant and durable call budget."""

from __future__ import annotations

import json
import logging
import threading
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from mgar_v3.domain import DomainError, digest
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory import extraction
from mgar_v3.memory.model import EpisodicDetail, MemoryDraft, SemanticDetail
from mgar_v3.memory.store import MemoryStore
from mgar_v3.memory.write import contains_memory_secret, unsafe_memory_text
from mgar_v3.settings import Settings

Row = dict[str, Any]
Connection = psycopg.Connection[Row]


def connect(settings: Settings) -> Connection:
    return psycopg.connect(settings.database_url.get_secret_value(), row_factory=dict_row)


def scope(settings: Settings) -> tuple[str, str, str]:
    return settings.project_id, settings.repository.lower(), settings.local_actor


def job_status(settings: Settings) -> list[Row]:
    with connect(settings) as conn:
        return conn.execute(
            "SELECT j.job_type,j.status,j.reason,count(*) AS count,min(j.created_at) AS oldest "
            ",EXTRACT(EPOCH FROM now()-min(j.created_at))::bigint AS oldest_age_seconds "
            "FROM knowledge.memory_jobs j JOIN knowledge.memory_source_events s "
            "USING(source_event_id) "
            "WHERE (project_id,repository,actor)=(%s,%s,%s) GROUP BY 1,2,3",
            scope(settings),
        ).fetchall()


def claim(
    settings: Settings, job_type: str | None = None, *, job_id: UUID | None = None
) -> Row | None:
    with connect(settings) as conn:
        return conn.execute(
            "WITH target AS (SELECT j.job_id FROM knowledge.memory_jobs j JOIN "
            "knowledge.memory_source_events s USING(source_event_id) WHERE "
            "(project_id,actor)=(%s,%s) AND (%s::text IS NULL OR job_type=%s) AND "
            "(%s::uuid IS NULL OR j.job_id=%s) AND "
            "((j.status IN ('queued','blocked') AND j.next_retry_at<=now()) OR "
            "(j.status='claimed' AND j.lease_deadline<=now())) "
            "ORDER BY j.next_retry_at,j.created_at,j.job_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED) "
            "UPDATE knowledge.memory_jobs j SET status='claimed',lease_owner=%s, "
            "lease_deadline=now()+interval '120 "
            "seconds',lease_epoch=lease_epoch+1,attempt=attempt+1 "
            "FROM target WHERE j.job_id=target.job_id RETURNING j.*",
            (
                settings.project_id,
                settings.local_actor,
                job_type,
                job_type,
                job_id,
                job_id,
                uuid4(),
            ),
        ).fetchone()


def owned(conn: Connection, job: Row) -> None:
    if not conn.execute(
        "SELECT 1 FROM knowledge.memory_jobs WHERE job_id=%s AND lease_epoch=%s AND lease_owner=%s "
        "AND input_hash=%s AND lease_deadline>clock_timestamp() AND status='claimed' FOR UPDATE",
        (job["job_id"], job["lease_epoch"], job["lease_owner"], job["input_hash"]),
    ).fetchone():
        raise DomainError("MEMORY_JOB_FENCED", "Job lease expired")


def source(conn: Connection, job: Row, settings: Settings) -> Row:
    row = conn.execute(
        "SELECT s.* FROM knowledge.memory_source_events s WHERE source_event_id=%s AND "
        "(project_id,repository,actor)=(%s,%s,%s) FOR UPDATE",
        (job["source_event_id"], *scope(settings)),
    ).fetchone()
    if row is None or settings.local_actor not in settings.allowed_actors:
        raise DomainError("MEMORY_SOURCE_DENIED", "Source outside current scope", 403)
    if conn.execute(
        "SELECT 1 FROM knowledge.memory_source_revocations WHERE source_event_id=%s",
        (row["source_event_id"],),
    ).fetchone():
        raise DomainError("MEMORY_SOURCE_REVOKED", "Source was revoked")
    if row["source_type"] == "verdict":
        proof = conn.execute(
            "SELECT 1 FROM app.verdicts v JOIN app.runs r USING(run_id) JOIN app.tickets k "
            "USING(ticket_id) JOIN app.threads t USING(thread_id) JOIN app.mandates m "
            "USING(mandate_id) "
            "WHERE v.verdict_id=%s AND v.run_id=%s AND v.report_hash=%s "
            "AND knowledge.memory_verdict_outcome(v.passed,v.details)=%s "
            "AND (t.project_id,t.repository,m.actor)=(%s,%s,%s)",
            (
                row["envelope"]["verdict_id"],
                row["run_id"],
                row["report_hash"],
                row["outcome"],
                *scope(settings),
            ),
        ).fetchone()
        if not proof:
            raise DomainError("MEMORY_SOURCE_CHANGED", "Verdict no longer matches")
    elif row["source_type"] == "coding":
        from mgar_v3.memory.coding import verify_source

        verify_source(conn, row)
    elif row["source_type"] in {"repair_receipt", "publication_receipt"}:
        from mgar_v3.memory.workbench import check_source

        check_source(conn, row)
    elif row["source_type"] == "workbench":
        proof = conn.execute(
            "SELECT 1 FROM app.workbench_transitions t JOIN app.workbench_tasks w USING(task_id) "
            "WHERE t.task_id=%s AND t.revision=%s AND t.to_phase=%s AND w.repository=%s",
            (
                row["envelope"]["task_id"],
                row["envelope"]["revision"],
                row["envelope"]["to_phase"],
                row["repository"],
            ),
        ).fetchone()
        if not proof:
            raise DomainError("MEMORY_SOURCE_CHANGED", "Workbench transition changed")
    elif row["source_type"] == "general":
        proof = conn.execute(
            "SELECT 1 FROM app.general_task_revisions r JOIN app.general_tasks t USING(task_id) "
            "WHERE t.task_id=%s AND revision=current_revision AND revision=%s AND "
            "state='completed' "
            "AND owner_user_id IS NULL AND membership_id IS NULL AND project_id=%s AND outcome=%s",
            (
                row["envelope"]["task_id"],
                row["envelope"]["revision"],
                settings.project_id,
                Jsonb(row["envelope"]["outcome"]),
            ),
        ).fetchone()
        if not proof:
            raise DomainError("MEMORY_SOURCE_CHANGED", "General task version or ownership changed")
    else:
        raise DomainError("MEMORY_SOURCE_TYPE_UNSUPPORTED", "Missing authoritative reader")
    return row


def envelope(row: Row, settings: Settings) -> Row:
    store = ArtifactStore(settings.artifact_root)
    if row["source_type"] == "coding":
        from mgar_v3.memory.coding import source_fields

        fields = source_fields(row, store)
    elif row["source_type"] in {"repair_receipt", "publication_receipt"}:
        from mgar_v3.memory.workbench import receipt_fields

        fields = receipt_fields(row, store)
    elif row["source_type"] == "workbench":
        fields = {"transition": f"{row['envelope']['from_phase']} -> {row['envelope']['to_phase']}"}
    elif row["source_type"] == "general":
        outcome = row["envelope"]["outcome"]
        fields = {"outcome_summary": outcome["summary"]}
        for ref in outcome["evidence"]:
            fields["receipt:" + ref["criterion_id"]] = store.read(ref["receipt_sha256"]).decode()
    else:
        fields = {"report": store.read(row["report_hash"]).decode("utf-8", "strict")}
        with connect(settings) as conn:
            claims = conn.execute(
                "SELECT c.quote,c.evidence_id,e.content_hash FROM app.repo_analysis_claims c "
                "JOIN app.evidence e USING(evidence_id) WHERE c.run_id=e.run_id "
                "AND c.run_id=%s AND e.project_id=%s ORDER BY c.created_at,c.claim_id",
                (row["run_id"], row["project_id"]),
            ).fetchall()
        for claim in claims:
            if claim["quote"].encode() not in store.read(claim["content_hash"]):
                raise DomainError("MEMORY_CLAIM_CHANGED", "Claim missing from verified evidence")
            key = "evidence:" + str(claim["evidence_id"])
            fields[key] = (fields.get(key, "") + "\n" + claim["quote"]).strip()

    serialized = json.dumps(fields, ensure_ascii=False)
    if len(serialized.encode()) > 64000:
        raise DomainError("MEMORY_SOURCE_TOO_LONG", "Source exceeds extraction limit")
    if contains_memory_secret(serialized) or unsafe_memory_text(serialized):
        raise DomainError("MEMORY_SOURCE_QUARANTINED", "Source withheld by content policy")
    return {"source_event_hash": row["source_hash"], "outcome": row["outcome"], "fields": fields}


def reserve(
    conn: Connection, job: Row, profile: extraction.ModelProfile, request_hash: str
) -> None:
    owned(conn, job)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (profile.profile_hash,))
    totals = conn.execute(
        "SELECT count(*) AS calls,coalesce(sum(coalesce(actual_micros,reserved_micros)),0) AS cost "
        "FROM knowledge.memory_model_calls WHERE profile_hash=%s",
        (profile.profile_hash,),
    ).fetchone()
    assert totals is not None
    if (
        totals["calls"] >= profile.max_calls
        or totals["cost"] + profile.reservation > profile.max_cost_micros
    ):
        raise DomainError("MEMORY_BUDGET_EXHAUSTED", "Job grant exhausted")
    conn.execute(
        "INSERT INTO knowledge.memory_model_calls(job_id,profile_hash,model,request_hash,"
        "request_version,state,reserved_micros) "
        "VALUES(%s,%s,%s,%s,'mi2-extraction-v2','dispatched',%s)",
        (job["job_id"], profile.profile_hash, profile.model_id, request_hash, profile.reservation),
    )


def result(job: Row, settings: Settings, env: Row, send: extraction.Send) -> extraction.Extraction:
    with connect(settings) as conn:
        owned(conn, job)
        existing = conn.execute(
            "SELECT * FROM knowledge.memory_model_calls WHERE job_id=%s", (job["job_id"],)
        ).fetchone()
        if existing and existing["state"] == "dispatched":
            conn.execute(
                "UPDATE knowledge.memory_model_calls SET state='unknown' WHERE job_id=%s",
                (job["job_id"],),
            )
    if existing:
        if existing["state"] != "known":
            raise DomainError("MEMORY_COST_UNKNOWN", "Reconciliation required")
        if not existing["response"]:
            raise DomainError("MEMORY_INVALID_RESULT", "Known unusable reply")
        return extraction.Extraction.model_validate(existing["response"])
    profile = extraction.authorize(settings)
    body = extraction.api_request(profile, env)
    request_hash = digest([str(job["job_id"]), job["input_hash"], profile.profile_hash, body])
    with connect(settings) as conn:
        source(conn, job, settings)
        reserve(conn, job, profile, request_hash)
    try:
        reply = send(settings, body)
        cost = profile.cost(reply.input_tokens, reply.output_tokens)
        if cost > profile.reservation:
            raise ValueError("unsettled usage")
    except Exception:
        with connect(settings) as conn:
            conn.execute(
                "UPDATE knowledge.memory_model_calls SET state='unknown' WHERE job_id=%s "
                "AND state='dispatched'",
                (job["job_id"],),
            )
        raise DomainError("MEMORY_COST_UNKNOWN", "Unconfirmed provider usage") from None
    parsed = None
    try:
        if reply.rejected_status:
            raise DomainError("MEMORY_MODEL_REJECTED", "Model provider rejected the request", 502)
        if reply.model_id != profile.model_id:
            raise DomainError("MEMORY_MODEL_MISMATCH", "Unexpected provider model")
        parsed = extraction.parse_reply(reply.content, env["source_event_hash"])
    finally:
        # A known reply may reconcile its own dispatch after takeover. Only the
        # current lease can admit it. Keep the original result digest even if rejected.
        with connect(settings) as conn:
            conn.execute(
                "UPDATE knowledge.memory_model_calls SET state='known',actual_micros=%s,"
                "usage=%s,provider_request_id=%s,response=%s,response_hash=%s WHERE job_id=%s "
                "AND request_hash=%s AND state IN ('unknown','dispatched')",
                (
                    cost,
                    Jsonb({"input": reply.input_tokens, "output": reply.output_tokens}),
                    reply.provider_id,
                    Jsonb(parsed.model_dump()) if parsed else None,
                    digest(reply.content),
                    job["job_id"],
                    request_hash,
                ),
            )
    return parsed


def _semantic_conflict(conn: Connection, row: Row, triple: extraction.Triple) -> bool:
    identity = [row[k] for k in ("project_id", "repository", "actor", "commit_sha")]
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        (digest([*identity[:3], triple.subject, triple.predicate]),),
    )
    conflicting = conn.execute(
        "SELECT m.memory_id FROM knowledge.memory_records m JOIN knowledge.memory_semantic d "
        "USING(memory_id) WHERE m.status IN ('active','stale') AND (project_id,repository,actor)="
        "(%s,%s,%s) AND (commit_sha IS NULL OR %s::text IS NULL OR commit_sha=%s) "
        "AND subject=%s AND predicate=%s AND object_value<>%s FOR UPDATE OF m",
        (*identity, identity[3], triple.subject, triple.predicate, triple.object_value),
    ).fetchall()
    for item in conflicting:
        conn.execute(
            "UPDATE knowledge.memory_records SET status='stale',stale_at=now(),"
            "stale_reason='CONFLICTING_SOURCE' WHERE memory_id=%s",
            (item["memory_id"],),
        )
    if conflicting:
        return True
    disputed = conn.execute(
        "SELECT 1 FROM knowledge.memory_candidates c JOIN knowledge.memory_jobs j USING(job_id) "
        "JOIN knowledge.memory_source_events s USING(source_event_id) WHERE c.status='quarantined' "
        "AND c.reason='CONFLICTING_SOURCE' AND (s.project_id,s.repository,s.actor)=(%s,%s,%s) "
        "AND (s.commit_sha IS NULL OR %s::text IS NULL OR s.commit_sha=%s) "
        "AND c.payload->'triple'->>'subject'=%s AND c.payload->'triple'->>'predicate'=%s "
        "AND c.payload->'triple'->>'object_value'<>%s AND NOT EXISTS(SELECT 1 "
        "FROM knowledge.memory_source_revocations x WHERE "
        "x.source_event_id=s.source_event_id) LIMIT 1",
        (*identity, identity[3], triple.subject, triple.predicate, triple.object_value),
    ).fetchone()
    return disputed is not None


def admit(
    conn: Connection,
    settings: Settings,
    job: Row,
    row: Row,
    env: Row,
    result: extraction.Extraction,
    summaries: list[str],
) -> None:
    if settings.memory_intelligence_enabled:
        raise DomainError(
            "MEMORY_GOVERNANCE_REQUIRED", "Use the Engine-governed candidate writer", 403
        )
    seen: set[str] = set()
    for ordinal, proposal in enumerate(result.candidates):
        candidate_hash = digest(proposal.model_dump(mode="json"))
        if candidate_hash in seen:
            continue
        seen.add(candidate_hash)
        status, reason = extraction.admission(proposal, env)
        if (
            status == "accepted"
            and proposal.triple
            and _semantic_conflict(conn, row, proposal.triple)
        ):
            status, reason = "quarantined", "CONFLICTING_SOURCE"
        payload = proposal.model_dump(mode="json")
        item = conn.execute(
            "INSERT INTO knowledge.memory_candidates(job_id,ordinal,payload,status,reason) "
            "VALUES(%s,%s,%s,%s,%s) RETURNING candidate_id",
            (job["job_id"], ordinal, Jsonb(payload), status, reason),
        ).fetchone()
        if status != "accepted":
            continue
        assert item is not None
        detail: EpisodicDetail | SemanticDetail
        if proposal.triple:
            detail = SemanticDetail(**proposal.triple.model_dump())
        elif row["source_type"] == "general":
            detail = EpisodicDetail(
                general_task_id=row["envelope"]["task_id"],
                general_revision=row["envelope"]["revision"],
                event_kind="general",
                occurred_at=row["created_at"],
            )
        else:
            detail = EpisodicDetail(
                ticket_id=row["ticket_id"],
                run_id=row["run_id"],
                event_kind=row["source_type"],
                occurred_at=row["created_at"],
            )
        quotes = [f.quote for f in proposal.facts]
        evidence = conn.execute(
            "SELECT DISTINCT e.evidence_id FROM app.repo_analysis_claims c JOIN app.evidence e "
            "USING(evidence_id) WHERE c.run_id=e.run_id AND c.run_id=%s AND c.quote=ANY(%s) "
            "AND e.project_id=%s ORDER BY e.evidence_id LIMIT 64",
            (row["run_id"], quotes, row["project_id"]),
        ).fetchall()
        draft = MemoryDraft(
            evidence_ids=[
                r["evidence_id"]
                for r in evidence
                if "evidence:" + str(r["evidence_id"]) in env["fields"]
            ],
            memory_kind=detail.kind,
            project_id=row["project_id"],
            repository=row["repository"],
            actor=row["actor"],
            commit=row["commit_sha"],
            scope="commit" if row["commit_sha"] else "repository",
            subject_key=f"mi2:{item['candidate_id']}",
            summary_hash=summaries[ordinal],
            artifact_hashes=[row["report_hash"]] if row["report_hash"] else [],
            verification_status="supported",
            detail=detail,
        )
        conn.execute(
            "INSERT INTO app.artifacts(content_hash,byte_count) VALUES (%s,%s) "
            "ON CONFLICT DO NOTHING",
            (draft.summary_hash, len(proposal.summary.encode())),
        )
        memory_id = uuid4()
        store = MemoryStore(settings)
        store._check_references(conn, draft)
        store._insert(conn, memory_id, draft)
        conn.execute(
            "INSERT INTO knowledge.memory_payloads_v2(memory_id,candidate_id,source_event_id,"
            "payload) VALUES (%s,%s,%s,%s)",
            (memory_id, item["candidate_id"], row["source_event_id"], Jsonb(payload)),
        )

        if proposal.proposed_kind == "episodic":
            from mgar_v3.memory.usage import register_origin

            register_origin(conn, row, memory_id, proposal)


def process_one(
    settings: Settings,
    *,
    send: extraction.Send = extraction.dispatch,
    job_type: str | None = None,
    job_id: UUID | None = None,
) -> bool:
    if settings.memory_intelligence_enabled:
        raise DomainError("MEMORY_GOVERNANCE_REQUIRED", "Use governed recovery for this scope", 403)
    job = claim(settings, job_type, job_id=job_id)
    if job is None:
        return False
    stop = threading.Event()
    heartbeat = threading.Thread(
        target=_renew_lease, args=(settings, job, stop), name="memory-job-lease", daemon=True
    )
    heartbeat.start()
    try:
        return _process_claimed(settings, job, send)
    finally:
        stop.set()
        heartbeat.join(timeout=10)


def _renew_lease(
    settings: Settings, job: Row, stop: threading.Event, interval: float = 30.0
) -> None:
    while not stop.wait(interval):
        try:
            with psycopg.connect(
                settings.database_url.get_secret_value(),
                connect_timeout=3,
                options="-c statement_timeout=3000",
            ) as conn:
                renewed = conn.execute(
                    "UPDATE knowledge.memory_jobs SET lease_deadline=clock_timestamp()+"
                    "interval '120 seconds' WHERE job_id=%s AND status='claimed' AND "
                    "lease_owner=%s AND lease_epoch=%s AND input_hash=%s "
                    "AND lease_deadline>clock_timestamp() RETURNING 1",
                    (job["job_id"], job["lease_owner"], job["lease_epoch"], job["input_hash"]),
                ).fetchone()
            if renewed is None:
                return
        except psycopg.Error as exc:
            logging.getLogger(__name__).warning(
                "Memory lease renewal failed: %s", type(exc).__name__
            )


def _process_claimed(settings: Settings, job: Row, send: extraction.Send) -> bool:
    try:
        with connect(settings) as conn:
            namespace = conn.execute(
                "SELECT repository FROM knowledge.memory_source_events "
                "WHERE source_event_id=%s AND (project_id,actor)=(%s,%s)",
                (job["source_event_id"], settings.project_id, settings.local_actor),
            ).fetchone()
            if not namespace:
                raise DomainError("MEMORY_SOURCE_DENIED", "Scope no longer readable")
            settings = settings.model_copy(update={"repository": namespace["repository"]})
            row = source(conn, job, settings)
        env = envelope(row, settings)
        if job["job_type"] == "extract" and row["source_type"] == "verdict":
            from mgar_v3.memory.usage import assess_actions, schedule_promotions

            with connect(settings) as conn:
                owned(conn, job)
                assess_actions(conn, row["run_id"], ArtifactStore(settings.artifact_root))
                schedule_promotions(conn, settings, row["run_id"])
        if job["job_type"] == "extract" and row["source_type"] == "coding":
            from mgar_v3.memory.coding import assess_source
            from mgar_v3.memory.usage import schedule_promotions

            with connect(settings) as conn:
                owned(conn, job)
                assess_source(conn, row, ArtifactStore(settings.artifact_root))
                schedule_promotions(conn, settings, row["run_id"])
        if job["job_type"] == "promote":
            raise DomainError(
                "MEMORY_OWNER_REVIEW_REQUIRED",
                "Submit the recipe to the pre-bound validation and Owner review workflow",
                403,
            )
        answer = result(job, settings, env, send)
        store = ArtifactStore(settings.artifact_root)
        summaries = [store.put(c.summary.encode()) for c in answer.candidates]
        with connect(settings) as conn:
            owned(conn, job)
            row = source(conn, job, settings)
            admit(conn, settings, job, row, env, answer, summaries)
            conn.execute(
                "UPDATE knowledge.memory_jobs SET status='completed',reason=NULL WHERE job_id=%s",
                (job["job_id"],),
            )
    except (DomainError, ValueError, OSError) as exc:
        reason = exc.code if isinstance(exc, DomainError) else "MEMORY_SOURCE_INVALID"
        terminal = reason not in {
            "MEMORY_MODEL_AUTHORIZATION_REQUIRED",
            "MODEL_CREDENTIAL_REQUIRED",
            "MEMORY_MODEL_AUTHORIZATION_INVALID",
            "MEMORY_COST_UNKNOWN",
            "MEMORY_BUDGET_EXHAUSTED",
            "MEMORY_OWNER_REVIEW_REQUIRED",
        }
        with connect(settings) as conn:
            conn.execute(
                "UPDATE knowledge.memory_jobs SET status=%s,reason=%s,"
                "next_retry_at=now()+interval '60 seconds' WHERE job_id=%s "
                "AND lease_epoch=%s AND status='claimed'",
                ("failed" if terminal else "blocked", reason, job["job_id"], job["lease_epoch"]),
            )
    return True
