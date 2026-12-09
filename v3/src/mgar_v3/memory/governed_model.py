"""A bounded generation with a separately authorized Engine ledger entry."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from mgar_v3.domain import DomainError, digest
from mgar_v3.memory import extraction, jobs, observation

if TYPE_CHECKING:
    from mgar_v3.memory.intelligence import Fence, MemoryIntelligence, Row


def generate(
    service: MemoryIntelligence,
    source: UUID,
    snapshot: Row,
    env: Row,
    send: extraction.Send,
    fence: Fence | None,
) -> extraction.Extraction:
    cfg = service.settings
    profile = extraction.authorize(cfg)
    body = extraction.api_request(profile, env)
    # The request is owned by the reviewed source and its ledger entry.
    identity = digest(["governed-extraction-v1", str(source), snapshot["fingerprint"]])
    request_hash = digest([identity, profile.profile_hash, body])
    with service.engine.transaction() as conn:
        if fence:
            fence(conn)
        if observation.snapshot(conn, cfg, source)["fingerprint"] != snapshot["fingerprint"]:
            raise DomainError("MEMORY_SOURCE_CHANGED", "Source changed before reservation")
        existing = conn.execute(
            "SELECT m.* FROM knowledge.memory_jobs j JOIN knowledge.memory_model_calls m "
            "USING(job_id) WHERE source_event_id=%s AND input_hash=%s",
            (source, identity),
        ).fetchone()
        if existing:
            if existing["request_hash"] != request_hash:
                raise DomainError(
                    "MEMORY_MODEL_REQUEST_CHANGED", "The reserved model request changed"
                )
            if existing["state"] != "known":
                raise DomainError("MEMORY_COST_UNKNOWN", "Reconcile the original dispatch")
            if not existing["response"]:
                raise DomainError("MEMORY_INVALID_RESULT", "Known rejected completion")
            return extraction.Extraction.model_validate(existing["response"])
        job = conn.execute(
            "INSERT INTO knowledge.memory_jobs(source_event_id,job_type,input_hash,status,"
            "lease_owner,lease_epoch,lease_deadline,attempt) VALUES(%s,'extract',%s,'claimed',%s,1,"
            "now()+interval '2 minutes',1) RETURNING *",
            (source, identity, uuid4()),
        ).fetchone()
        assert job
        jobs.reserve(conn, job, profile, request_hash)
        # The request is owned by the reviewed source and its ledger entry.
        conn.execute(
            "UPDATE knowledge.memory_jobs SET status='blocked',next_retry_at='infinity',"
            "reason='MEMORY_MODEL_DISPATCHED' WHERE job_id=%s",
            (job["job_id"],),
        )
    try:
        reply = send(cfg, body)
        actual = profile.cost(reply.input_tokens, reply.output_tokens)
        if actual > profile.reservation:
            raise ValueError("Unknown provider usage")
    except Exception:
        with service.engine.transaction() as conn:
            conn.execute(
                "UPDATE knowledge.memory_model_calls SET state='unknown' WHERE job_id=%s",
                (job["job_id"],),
            )
        raise DomainError("MEMORY_COST_UNKNOWN", "Usage or delivery is unknown") from None
    result = None
    try:
        if reply.rejected_status:
            raise DomainError("MEMORY_MODEL_REJECTED", "The model rejected the request")
        if reply.model_id != profile.model_id:
            raise DomainError("MEMORY_MODEL_MISMATCH", "Returned model differs from authorization")
        result = extraction.parse_reply(reply.content, snapshot["fingerprint"])
        # Working state belongs to the live task, including on replay of this model receipt.
        result = result.model_copy(
            update={"candidates": [c for c in result.candidates if c.proposed_kind != "working"]}
        )
        return result
    finally:
        with service.engine.transaction() as conn:
            conn.execute(
                "UPDATE knowledge.memory_model_calls SET state='known',actual_micros=%s,"
                "provider_request_id=%s,response=%s,response_hash=%s,usage=%s WHERE job_id=%s",
                (
                    actual,
                    reply.provider_id,
                    Jsonb(result.model_dump()) if result else None,
                    digest(reply.content),
                    Jsonb({"input": reply.input_tokens, "output": reply.output_tokens}),
                    job["job_id"],
                ),
            )
            conn.execute(
                "UPDATE knowledge.memory_jobs SET status=%s,reason=%s WHERE job_id=%s",
                (
                    "completed" if result else "failed",
                    None if result else "MEMORY_INVALID_RESULT",
                    job["job_id"],
                ),
            )
