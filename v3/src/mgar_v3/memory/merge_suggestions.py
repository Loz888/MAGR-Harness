"""Review-only semantic neighbors of a grounded proposal, using the active dense index."""

from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from mgar_v3.domain import DomainError
from mgar_v3.memory import jobs, observation
from mgar_v3.memory.hybrid import IndexService

if TYPE_CHECKING:
    from mgar_v3.memory.intelligence import MemoryIntelligence

Row = dict[str, Any]
REVIEWABLE = {"conflict", "awaiting_approval", "awaiting_evidence"}
MIN_COSINE = 0.80
MAX_SUGGESTIONS = 3


def current(conn: jobs.Connection, svc: "MemoryIntelligence", row: Row) -> bool:
    if row["status"] not in REVIEWABLE:
        return False
    valid = conn.execute(
        "SELECT 1 FROM knowledge.review_candidates WHERE candidate_id=%s AND revision=%s "
        "AND candidate_digest=%s AND status=%s AND expires_at>clock_timestamp()",
        (row["candidate_id"], row["revision"], row["candidate_digest"], row["status"]),
    ).fetchone()
    if not valid:
        return False
    try:
        snap = observation.snapshot(conn, svc.settings, row["source_event_id"])
    except DomainError:
        return False
    return bool(snap["fingerprint"] == row["source_fingerprint"])


def suggestions(svc: "MemoryIntelligence", row: Row) -> Row:
    result: Row = {"status": "ineligible", "items": [], "minimum_cosine": MIN_COSINE}
    with svc.engine.transaction() as conn:
        if not current(conn, svc, row):
            return result

    index = IndexService(svc.settings, engine=svc.engine)
    if not index.status().get("generation_id"):
        return {**result, "status": "unavailable", "reason": "MEMORY_INDEX_NOT_READY"}
    try:
        search = index.search_engineering(
            row["payload"]["summary"],
            top_k=12,
            candidate_k=32,
            kinds=[row["kind"]],
            actor=row["actor"],
            execution_mode=row["execution_mode"],
            commit=row["commit_sha"],
            mode="dense",
        )
    except DomainError as exc:
        return {**result, "status": "unavailable", "reason": exc.code}
    if search["actual_mode"] != "dense":
        return {**result, "status": "unavailable", "reason": search.get("degraded_reason")}

    result.update(status="ready", generation_id=search["generation_id"])
    hits = [
        h for h in search["hits"] if h["dense_score"] is not None and h["dense_score"] >= MIN_COSINE
    ]
    with svc.engine.transaction() as conn:
        if not current(conn, svc, row):
            return {**result, "status": "ineligible"}
        # Recheck ACL, source mode, commit, active generation, formal lifecycle and
        # exact indexed revision together before exposing any target identifier.
        rows = conn.execute(
            "SELECT c.candidate_id,c.formal_id memory_id,c.candidate_digest,c.revision,"
            "c.payload,idx.version FROM knowledge.review_candidates c JOIN "
            "knowledge.memory_records m ON m.memory_id=c.formal_id JOIN "
            "knowledge.memory_index_sources idx ON idx.memory_id=m.memory_id JOIN "
            "knowledge.memory_index_generations g ON g.namespace=idx.namespace JOIN "
            "knowledge.memory_search_documents d ON (d.generation_id,d.memory_id,d.version)="
            "(g.generation_id,m.memory_id,idx.version) WHERE g.generation_id=%s AND "
            "g.state='active' AND idx.namespace=%s AND idx.source_mode=%s AND c.status='accepted' "
            "AND m.status='active' AND c.formal_id=ANY(%s::uuid[]) AND "
            "(c.project_id,c.repository,c.actor,c.kind,c.execution_mode)=(%s,%s,%s,%s,%s) "
            "AND c.commit_sha IS NOT DISTINCT FROM %s AND m.commit_sha IS NOT DISTINCT FROM %s "
            "AND c.formal_id IS DISTINCT FROM %s AND c.summary_hash<>%s "
            "AND c.payload->>'outcome'=%s",
            (
                search["generation_id"],
                Jsonb(index.namespace),
                row["execution_mode"],
                [h["memory_id"] for h in hits],
                *jobs.scope(svc.settings),
                row["kind"],
                row["execution_mode"],
                row["commit_sha"],
                row["commit_sha"],
                row["predecessor_id"],
                row["summary_hash"],
                row["payload"]["outcome"],
            ),
        ).fetchall()
    allowed = {(r["memory_id"], r["version"]): r for r in rows}
    for hit in hits:
        target = allowed.get((hit["memory_id"], hit["version"]))
        if not target:
            continue
        p, q = row["payload"].get("triple"), target["payload"].get("triple")
        if (
            p
            and q
            and (p["subject"], p["predicate"]) == (q["subject"], q["predicate"])
            and (p["object_value"] != q["object_value"])
        ):
            continue
        result["items"].append(
            {
                **{
                    k: target[k]
                    for k in (
                        "candidate_id",
                        "memory_id",
                        "candidate_digest",
                        "revision",
                        "version",
                    )
                },
                "summary_excerpt": target["payload"]["summary"][:240],
                "cosine_similarity": hit["dense_score"],
            }
        )
        if len(result["items"]) == MAX_SUGGESTIONS:
            break
    return result
