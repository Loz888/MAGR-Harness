"""Compensate committed results without replaying the task or its external actions."""

from typing import Any
from uuid import uuid4

import psycopg

from mgar_v3.coordination.engine import Connection, Engine
from mgar_v3.domain import DomainError
from mgar_v3.settings import Settings

_UNKNOWN = {"MEMORY_MODEL_DISPATCH_UNKNOWN", "MEMORY_MODEL_USAGE_UNKNOWN", "MEMORY_MODEL_UNKNOWN"}


def recover_one(
    engine: Engine, settings: Settings, *, all_repositories: bool = False
) -> dict[str, Any] | None:
    from mgar_v3.memory.intelligence import MemoryIntelligence

    lease = uuid4()
    repository = None if all_repositories else settings.repository.lower()
    with engine.transaction() as conn:
        selected = conn.execute(
            "SELECT s.source_event_id,s.repository FROM knowledge.memory_source_events s "
            "LEFT JOIN knowledge.memory_observation_recovery j USING(source_event_id) "
            "WHERE (s.project_id,s.actor)=(%s,%s) AND (%s::text IS NULL OR s.repository=%s) AND "
            "(j.source_event_id IS NULL OR (j.state IN ('claimed','failed') "
            "AND j.next_attempt_at<=clock_timestamp())) "
            "ORDER BY COALESCE(j.next_attempt_at,s.created_at),s.source_event_id "
            "LIMIT 1 FOR UPDATE OF s SKIP LOCKED",
            (settings.project_id, settings.local_actor, repository, repository),
        ).fetchone()
        if not selected:
            return None
        source_id = selected["source_event_id"]
        settings = settings.model_copy(update={"repository": selected["repository"]})
        conn.execute(
            "INSERT INTO knowledge.memory_observation_recovery(source_event_id,attempt,state,"
            "lease_id,next_attempt_at) VALUES(%s,1,'claimed',%s,now()+interval '5 minutes') "
            "ON CONFLICT(source_event_id) DO UPDATE SET state='claimed',attempt="
            "knowledge.memory_observation_recovery.attempt+1,lease_id=excluded.lease_id,"
            "reason=NULL,updated_at=now(),next_attempt_at=excluded.next_attempt_at",
            (source_id, lease),
        )

    def fence(conn: Connection) -> None:
        if not conn.execute(
            "SELECT 1 FROM knowledge.memory_observation_recovery WHERE "
            "source_event_id=%s AND lease_id=%s AND state='claimed' "
            "AND next_attempt_at>clock_timestamp() FOR UPDATE",
            (source_id, lease),
        ).fetchone():
            raise DomainError("MEMORY_RECOVERY_FENCED", "Observation lease expired", 409)

    reason = None
    try:
        from mgar_v3.memory.extraction import dispatch

        MemoryIntelligence(engine, settings).extract(
            source_id,
            send=dispatch if settings.memory_extraction_mode == "model" else None,
            fence=fence,
        )
        with engine.transaction() as conn:
            fence(conn)
            event = conn.execute(
                "SELECT * FROM knowledge.memory_source_events WHERE source_event_id=%s",
                (source_id,),
            ).fetchone()
            if event and event["source_type"] == "verdict":
                from mgar_v3.memory.usage import assess_actions

                assess_actions(conn, event["run_id"], engine.artifacts)
            if event and event["source_type"] == "coding":
                from mgar_v3.memory.coding import assess_source

                assess_source(conn, event, engine.artifacts)
        state = "complete"
    except (DomainError, OSError, psycopg.Error, ValueError) as exc:
        reason = exc.code if isinstance(exc, DomainError) else type(exc).__name__
        state = "blocked" if (reason in _UNKNOWN or "UNKNOWN" in reason) else "failed"
    with engine.transaction() as conn:
        fence(conn)
        if state == "complete":
            conn.execute(
                "UPDATE knowledge.memory_jobs j SET status='completed', "
                "reason='MEMORY_GOVERNED_OBSERVATION' FROM knowledge.memory_source_events s "
                "WHERE j.source_event_id=s.source_event_id AND s.source_event_id=%s "
                "AND j.job_type='extract' AND j.input_hash=s.source_hash AND j.status='queued' "
                "AND NOT EXISTS(SELECT 1 FROM knowledge.memory_model_calls c "
                "WHERE c.job_id=j.job_id)",
                (source_id,),
            )
        conn.execute(
            "UPDATE knowledge.memory_observation_recovery SET state=%s,reason=%s,updated_at=now(),"
            "next_attempt_at=now()+make_interval(secs=>least(3600,30*attempt)::int) "
            "WHERE source_event_id=%s AND lease_id=%s",
            (state, reason, source_id, lease),
        )
    return {"source_event_id": source_id, "status": state, "reason": reason}


def recover_batch(engine: Engine, settings: Settings, limit: int = 50) -> dict[str, Any]:
    if not 1 <= limit <= 200:
        raise DomainError("MEMORY_BATCH_LIMIT", "Recovery limit must be between 1 and 200", 422)
    results = []
    for _ in range(limit):
        item = recover_one(engine, settings)
        if item is None:
            break
        results.append(item)
    return {
        "processed": len(results),
        "items": results,
        "status": "failed" if any(r["status"] != "complete" for r in results) else "ready",
    }


def capabilities(engine: Engine, settings: Settings) -> dict[str, Any]:
    from mgar_v3.memory.extraction import authorize
    from mgar_v3.memory.hybrid import IndexService
    from mgar_v3.rag.bge import BGEClient
    from mgar_v3.rag.cross_encoder import PIN

    try:
        model = {"model": authorize(settings).model_id, "authorized": True}
    except DomainError as exc:
        model = {"authorized": False, "reason": exc.code}
    status = IndexService(settings, engine=engine).status()
    return {
        "enabled": settings.memory_intelligence_enabled,
        "automatic_extraction": settings.memory_extraction_mode,
        "extraction_model": model,
        "configured_retrieval_mode": settings.memory_retrieval_mode,
        "embedding_signature": BGEClient(settings).signature,
        "index": status,
        "reranker_revision": PIN["revision"],
        "context_token_limit": settings.memory_context_tokens,
        "recipe_verifier": "repository-analysis-document-quote-v1",
    }
