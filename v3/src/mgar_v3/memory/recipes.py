"""Engine-owned binding and verification for a versioned read-only documentation recipe."""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from mgar_v3.coordination.engine import Connection
from mgar_v3.domain import DomainError, digest
from mgar_v3.memory.extraction import Method
from mgar_v3.repository_analysis.domain import ReadFileCall, RecipeSelection

Row = dict[str, Any]
STEP_KEY = "memory-recipe:read-document:v1"
_DOC_PATH = re.compile(r"(?:README(?:\.[\w-]+)?\.md|docs/[\w./-]+\.md)", re.I)


def _criteria(method: Method) -> tuple[str, str]:
    """The registered verifier understands a full document read followed by exact quote lookup."""
    if (
        [s.action for s in method.steps] != ["read_document", "find_quote"]
        or [s.expected_observation for s in method.steps] != ["loaded", "found"]
        or method.success_checks != ["found"]
        or set(method.preconditions) != {"pinned_version", "document_available"}
        or set(method.stop_conditions) != {"missing_source", "missing_quote"}
        or len({s.step_id for s in method.steps}) != len(method.steps)
    ):
        raise DomainError("RECIPE_VERIFIER_UNSUPPORTED", "No verifier for these recipe steps", 422)
    path, quote = (s.argument for s in method.steps)
    if not _DOC_PATH.fullmatch(path) or any(p in {"", ".", ".."} for p in path.split("/")):
        raise DomainError(
            "RECIPE_PATH_UNSUPPORTED", "Expected a repository documentation path", 422
        )
    return path, quote


def bind(conn: Connection, run_id: UUID, selection: RecipeSelection) -> None:
    row = conn.execute(
        "SELECT c.*,r.run_id,r.ticket_id,r.question,r.input_revision,r.execution_epoch,"
        "t.thread_id,t.mandate_id,a.authorization_hash FROM app.runs r JOIN app.tickets t "
        "USING(ticket_id) JOIN app.threads th USING(thread_id) JOIN app.mandates m "
        "USING(mandate_id) "
        "JOIN app.repo_analysis_runs a USING(run_id) JOIN knowledge.review_candidates c ON "
        "(c.project_id,c.repository,c.actor,c.execution_mode,c.commit_sha)="
        "(th.project_id,th.repository,m.actor,r.execution_mode,a.resolved_commit) "
        "WHERE r.run_id=%s AND r.status='queued' AND r.execution_epoch=0 AND t.status='open' "
        "AND c.candidate_id=%s AND c.candidate_digest=%s AND c.kind='procedural' "
        "AND NOT EXISTS(SELECT 1 FROM knowledge.memory_source_revocations x WHERE "
        "x.source_event_id=c.source_event_id) FOR UPDATE OF c",
        (run_id, selection.candidate_id, selection.candidate_digest),
    ).fetchone()
    if not row:
        raise DomainError("RECIPE_BINDING_DENIED", "Recipe unavailable for this task", 403)
    if selection.validation_task:
        eligible = row["status"] in {"awaiting_evidence", "awaiting_approval"}
    else:
        eligible = row["status"] == "accepted" and bool(
            conn.execute(
                "SELECT 1 FROM knowledge.memory_active_procedures WHERE memory_id=%s",
                (row["formal_id"],),
            ).fetchone()
        )
    if not eligible:
        raise DomainError("RECIPE_BINDING_STATE", "Recipe state does not permit this use", 409)
    method = Method.model_validate(row["payload"]["method"])
    path, quote = _criteria(method)
    if row["recipe_hash"] != digest(method.model_dump(mode="json")):
        raise DomainError("RECIPE_DIGEST_CHANGED", "Stored recipe content changed", 409)
    conn.execute(
        "INSERT INTO knowledge.memory_recipe_bindings(run_id,ticket_id,family_id,candidate_id,"
        "candidate_digest,recipe_hash,recipe_version,execution_mode,input_revision,execution_epoch,"
        "mandate_id,authorization_hash,case_hash,validation_task,path,success_quote) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            run_id,
            row["ticket_id"],
            row["thread_id"],
            row["candidate_id"],
            row["candidate_digest"],
            row["recipe_hash"],
            row["revision"],
            row["execution_mode"],
            row["input_revision"],
            row["execution_epoch"] + 1,
            row["mandate_id"],
            row["authorization_hash"],
            digest([row["repository"], " ".join(row["question"].casefold().split())]),
            selection.validation_task,
            path,
            quote,
        ),
    )


def permitted_read(conn: Connection, run_id: UUID, epoch: int) -> ReadFileCall | None:
    row = conn.execute(
        "SELECT b.path FROM knowledge.memory_recipe_bindings b JOIN app.runs r USING(run_id) "
        "JOIN app.tickets t ON t.ticket_id=r.ticket_id JOIN app.repo_analysis_runs a USING(run_id) "
        "JOIN knowledge.review_candidates c USING(candidate_id) WHERE b.run_id=%s "
        "AND r.status='running' AND t.status='open' AND b.ticket_id=r.ticket_id "
        "AND (b.execution_epoch,b.input_revision,b.authorization_hash,b.recipe_hash)="
        "(r.execution_epoch,r.input_revision,a.authorization_hash,c.recipe_hash) "
        "AND r.execution_epoch=%s AND c.candidate_digest=b.candidate_digest AND "
        "((b.validation_task AND c.status IN ('awaiting_evidence','awaiting_approval')) "
        "OR (NOT b.validation_task AND c.status='accepted' AND EXISTS(SELECT 1 FROM "
        "knowledge.memory_active_procedures m WHERE m.memory_id=c.formal_id))) "
        "AND NOT EXISTS(SELECT 1 FROM knowledge.memory_source_revocations x "
        "WHERE x.source_event_id=c.source_event_id)",
        (run_id, epoch),
    ).fetchone()
    return ReadFileCall(tool="read_file", path=row["path"]) if row else None


def support(conn: Connection, candidate_id: UUID) -> list[Row]:
    rows = conn.execute(
        "SELECT b.run_id,b.family_id,b.case_hash,v.verdict_id,v.source_event_id,"
        "v.tool_call_id,v.evidence_id,v.report_hash,v.passed FROM "
        "knowledge.memory_recipe_bindings b "
        "JOIN knowledge.review_candidates c USING(candidate_id) "
        "JOIN knowledge.memory_recipe_verdicts v ON v.run_id=b.run_id AND "
        "v.recipe_hash=b.recipe_hash "
        "JOIN app.runs r ON r.run_id=b.run_id JOIN app.verdicts a ON a.verdict_id=v.verdict_id "
        "AND a.run_id=r.run_id AND a.report_hash=v.report_hash "
        "WHERE c.candidate_id=%s AND b.validation_task AND b.candidate_digest=c.candidate_digest "
        "AND b.recipe_hash=c.recipe_hash AND (r.input_revision,r.execution_epoch,r.ticket_id,"
        "r.execution_mode,r.report_hash)=(v.input_revision,v.execution_epoch,b.ticket_id,"
        "b.execution_mode,v.report_hash) AND NOT EXISTS (SELECT 1 FROM "
        "knowledge.memory_source_revocations x WHERE x.source_event_id IN "
        "(v.source_event_id,c.source_event_id)) ORDER BY v.created_at,b.run_id",
        (candidate_id,),
    ).fetchall()
    if any(not row["passed"] for row in rows):
        return []
    # Each independent root must also have a distinct frozen task input.
    cases: set[str] = set()
    families: set[UUID] = set()
    result = []
    for row in rows:
        if row["case_hash"] not in cases and row["family_id"] not in families:
            result.append(row)
        cases.add(row["case_hash"])
        families.add(row["family_id"])
    return result


def finish(conn: Connection, run_id: UUID) -> None:
    """Bind the actual tool evidence and verified report, before committing the terminal Run."""
    row = conn.execute(
        "SELECT b.*,r.report_hash,a.passed,a.verdict_id,s.source_event_id,t.call_id,t.evidence_id,"
        "EXISTS(SELECT 1 FROM app.repo_analysis_claims q WHERE q.run_id=r.run_id "
        "AND q.evidence_id=t.evidence_id AND q.quote=b.success_quote) AS verified_quote "
        "FROM knowledge.memory_recipe_bindings b JOIN app.runs r USING(run_id) "
        "JOIN app.repo_analysis_runs ar USING(run_id) JOIN knowledge.review_candidates c "
        "USING(candidate_id) JOIN app.verdicts a ON a.run_id=r.run_id AND "
        "a.report_hash=r.report_hash "
        "JOIN knowledge.memory_source_events s ON s.source_key='verdict:'||a.verdict_id "
        "LEFT JOIN app.repo_tool_calls t ON t.run_id=b.run_id AND t.step_key=%s AND "
        "t.tool='read_file' "
        "AND t.status='succeeded' AND EXISTS(SELECT 1 FROM app.evidence e WHERE "
        "e.evidence_id=t.evidence_id AND e.run_id=b.run_id AND e.content_hash=t.result_hash AND "
        "e.source_uri=t.result_uri AND e.source_version=t.result_version) "
        "AND t.result_uri=('github://'||c.repository||'@'||ar.resolved_commit||'/'||b.path) "
        "AND t.created_at>=b.created_at WHERE b.run_id=%s AND (b.input_revision,b.execution_epoch,"
        "b.recipe_hash,b.candidate_digest)=(r.input_revision,r.execution_epoch,c.recipe_hash,"
        "c.candidate_digest) AND r.status IN ('succeeded','failed') FOR UPDATE OF c",
        (STEP_KEY, run_id),
    ).fetchone()
    if not row:
        return
    passed = bool(row["passed"] and row["verified_quote"] and row["call_id"] and row["evidence_id"])
    conn.execute(
        "INSERT INTO "
        "knowledge.memory_recipe_verdicts(run_id,recipe_hash,source_event_id,verdict_id,"
        "tool_call_id,evidence_id,execution_epoch,input_revision,report_hash,passed,reason) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(run_id) DO NOTHING",
        (
            run_id,
            row["recipe_hash"],
            row["source_event_id"],
            row["verdict_id"],
            row["call_id"],
            row["evidence_id"],
            row["execution_epoch"],
            row["input_revision"],
            row["report_hash"],
            passed,
            "EXACT_VERIFIED_QUOTE" if passed else "RECIPE_CRITERION_UNMET",
        ),
    )
    if not passed:
        conn.execute(
            "UPDATE knowledge.memory_records SET status='stale',stale_at=now(),"
            "stale_reason='RECIPE_VERIFICATION_FAILED' WHERE status='active' AND memory_id="
            "(SELECT formal_id FROM knowledge.review_candidates WHERE candidate_id=%s)",
            (row["candidate_id"],),
        )
        conn.execute(
            "UPDATE knowledge.review_candidates SET status='awaiting_evidence',"
            "revision=revision+1 WHERE candidate_id=%s AND "
            "status='awaiting_approval'",
            (row["candidate_id"],),
        )
    elif len(support(conn, row["candidate_id"])) >= 3:
        conn.execute(
            "UPDATE knowledge.review_candidates SET status='awaiting_approval',"
            "revision=revision+1 WHERE candidate_id=%s AND status='awaiting_evidence'",
            (row["candidate_id"],),
        )
