"""Receipt-bound adoption of a read-only documentation lookup strategy."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from mgar_v3.domain import DomainError, digest
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory import extraction
from mgar_v3.memory.jobs import Connection, Row, connect, scope
from mgar_v3.memory.model import MemoryDraft, ProceduralDetail
from mgar_v3.memory.store import MemoryStore
from mgar_v3.settings import Settings

# The built-in verifier can independently evaluate this read-only primitive.
# Other methods remain candidates until a verifier can check their actions.
_DOC = re.compile(r"(?:README(?:\.[A-Za-z-]+)?\.md|docs/[A-Za-z0-9_./-]+\.md)$", re.I)


def register_origin(
    conn: Connection, row: Row, memory_id: UUID, proposal: extraction.Proposal
) -> None:
    if row["source_type"] != "verdict" or row["outcome"] != "success" or not row["commit_sha"]:
        return
    observations = conn.execute(
        "SELECT c.quote,e.source_uri,e.evidence_id FROM app.repo_analysis_claims c JOIN "
        "app.evidence e USING(evidence_id) JOIN app.repo_tool_calls t ON "
        "t.evidence_id=e.evidence_id "
        "WHERE c.run_id=%s AND e.run_id=c.run_id AND t.run_id=c.run_id AND t.status='succeeded' "
        "AND t.tool='read_file' AND c.quote=ANY(%s) ORDER BY e.source_uri,c.quote",
        (row["run_id"], [f.quote for f in proposal.facts]),
    ).fetchall()
    for obs in observations:
        prefix = f"github://{row['repository']}@{row['commit_sha']}/"
        locator = obs["source_uri"].removeprefix(prefix)
        if locator == obs["source_uri"] or not _DOC.fullmatch(locator) or ".." in locator:
            continue
        identity = [row[k] for k in ("project_id", "repository", "actor", "commit_sha")]
        lineage_id = digest([*identity, locator, obs["quote"], "read-document-v1"])
        conn.execute(
            "INSERT INTO knowledge.memory_strategies VALUES (%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT DO NOTHING",
            (lineage_id, *identity, locator, obs["quote"]),
        )
        conn.execute(
            "INSERT INTO knowledge.memory_strategy_origins VALUES (%s,%s,%s)",
            (memory_id, lineage_id, obs["evidence_id"]),
        )
        break


def run_scope(conn: Connection, run_id: UUID) -> Row:
    row = conn.execute(
        "WITH RECURSIVE chain AS (SELECT r.run_id,r.parent_run_id FROM app.repo_analysis_runs r "
        "WHERE run_id=%s UNION SELECT r.run_id,r.parent_run_id FROM app.repo_analysis_runs r JOIN "
        "chain c ON r.run_id=c.parent_run_id) SELECT "
        "t.project_id,a.repository,m.actor,a.resolved_commit,"
        "t.thread_id AS family,a.task FROM chain c JOIN app.runs r USING(run_id) JOIN "
        "app.tickets k "
        "USING(ticket_id) JOIN app.threads t USING(thread_id) JOIN app.mandates m "
        "USING(mandate_id) "
        "JOIN app.repo_analysis_runs a ON a.run_id=%s WHERE c.parent_run_id IS NULL "
        "AND a.repository=t.repository AND m.project_id=t.project_id AND EXISTS ("
        "SELECT 1 FROM app.runs ar JOIN app.tickets ak USING(ticket_id) "
        "JOIN app.threads at USING(thread_id) JOIN app.mandates am USING(mandate_id) "
        "WHERE ar.run_id=a.run_id AND (at.project_id,at.repository,am.actor,am.project_id)="
        "(t.project_id,t.repository,m.actor,t.project_id))",
        (run_id, run_id),
    ).fetchone()
    if not row:
        raise DomainError("MEMORY_FAMILY_UNKNOWN", "Missing authoritative task lineage")
    return row


def _readable(conn: Connection, run: Row, memory_id: UUID) -> Row | None:
    return conn.execute(
        "SELECT m.*,s.lineage_id,s.locator,s.expected FROM knowledge.memory_records m "
        "LEFT JOIN knowledge.memory_strategy_origins o USING(memory_id) LEFT JOIN "
        "knowledge.memory_strategies s USING(lineage_id) WHERE memory_id=%s AND m.status='active' "
        "AND m.memory_kind<>'working' AND (m.project_id,m.repository,m.actor)=(%s,%s,%s) "
        "AND EXISTS(SELECT 1 FROM knowledge.memory_index_sources v WHERE v.memory_id=m.memory_id "
        "AND v.namespace=jsonb_build_array('engineering',m.project_id,m.repository,m.actor)) "
        "AND (m.commit_sha IS NULL OR m.commit_sha=%s) AND (m.memory_kind<>'procedural' OR "
        "m.memory_id IN (SELECT memory_id FROM knowledge.memory_active_procedures))",
        (memory_id, run["project_id"], run["repository"], run["actor"], run["resolved_commit"]),
    ).fetchone()


def _event(
    conn: Connection,
    run_id: UUID,
    run: Row,
    mem: Row,
    stage: str,
    *,
    binding: Row,
    parent: Row | None = None,
    call: UUID | None = None,
    action: UUID | None = None,
    request: str | None = None,
    outcome: str | None = None,
) -> str:
    call_id = call or (parent and parent["call_id"])
    req = request or (parent and parent["request_hash"])
    parent_id = parent and parent["usage_id"]
    key = digest(
        [str(run_id), str(mem["memory_id"]), stage, str(call_id), str(action), parent_id, binding]
    )
    conn.execute(
        "INSERT INTO knowledge.memory_usage_events(memory_id,content_hash,family_id,run_id,"
        "request_hash,call_id,action_id,parent_id,stage,binding,event_key,outcome) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(event_key) DO NOTHING",
        (
            mem["memory_id"],
            mem["summary_hash"],
            str(run["family"]),
            run_id,
            req,
            call_id,
            action,
            parent_id,
            stage,
            Jsonb(binding),
            key,
            outcome,
        ),
    )

    return key


def retrieved(
    settings: Settings, run_id: UUID, bindings: dict[UUID, Row], query: str
) -> dict[UUID, str]:
    events: dict[UUID, str] = {}
    if not bindings:
        return events
    operation = str(uuid4())
    with connect(settings) as conn:
        run = run_scope(conn, run_id)
        for mid, ref in bindings.items():
            mem = _readable(conn, run, mid)
            if not mem:
                continue
            chunk = conn.execute(
                "SELECT left(c.body,600) AS excerpt FROM knowledge.memory_search_chunks c "
                "JOIN knowledge.memory_search_documents d USING(generation_id,memory_id) "
                "JOIN knowledge.memory_index_generations g USING(generation_id) "
                "WHERE c.generation_id=%s AND c.memory_id=%s AND c.ordinal=%s AND "
                "c.content_hash=%s AND d.version=%s AND g.state='active' AND "
                "g.namespace=jsonb_build_array('engineering',%s::text,%s::text,%s::text)",
                (
                    ref["generation"],
                    mid,
                    ref["ordinal"],
                    ref["chunk_hash"],
                    ref["version"],
                    run["project_id"],
                    run["repository"],
                    run["actor"],
                ),
            ).fetchone()
            if chunk:
                events[mid] = _event(
                    conn,
                    run_id,
                    run,
                    mem,
                    "retrieved",
                    binding={
                        **ref,
                        "retrieval_id": operation,
                        "query_hash": digest(query),
                        "excerpt_hash": digest(chunk["excerpt"]),
                    },
                )
    return events


def readable_hit(conn: Connection, run: Row, run_id: UUID, note: Row) -> tuple[Row, Row] | None:
    mid = UUID(note["memory_id"])
    mem = _readable(conn, run, mid)
    if mem is None or not note.get("retrieval_event"):
        return None
    prior = conn.execute(
        "SELECT u.*,left(c.body,600) AS excerpt FROM knowledge.memory_usage_events u "
        "JOIN knowledge.memory_index_generations g ON "
        "g.generation_id::text=u.binding->>'generation' AND g.state='active' "
        "JOIN knowledge.memory_search_chunks c ON c.generation_id=g.generation_id "
        "AND c.memory_id=u.memory_id AND c.ordinal=(u.binding->>'ordinal')::int "
        "AND c.content_hash=u.binding->>'chunk_hash' JOIN knowledge.memory_search_documents d "
        "ON d.memory_id=c.memory_id AND d.generation_id=c.generation_id "
        "AND d.version=(u.binding->>'version')::bigint WHERE u.run_id=%s AND u.memory_id=%s "
        "AND u.stage='retrieved' AND u.event_key=%s AND u.content_hash=%s",
        (run_id, mid, note["retrieval_event"], mem["summary_hash"]),
    ).fetchone()
    if prior is None or note.get("text", "") != prior["excerpt"]:
        return None
    return mem, prior


def sent_memories(
    settings: Settings, run_id: UUID, body: Row, *, call: UUID | None = None, decision: Any = None
) -> None:
    data = json.loads(body["messages"][1]["content"])
    notes = [*data.get("relevant_memories", []), *data.get("known_failures", [])]
    if not notes:
        return
    request = hashlib.sha256(
        json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    with connect(settings) as conn:
        run = run_scope(conn, run_id)
        for note in notes:
            mid = UUID(note["memory_id"])
            if not call:
                if (
                    not readable_hit(conn, run, run_id, note)
                    or run["actor"] not in settings.allowed_actors
                    or run["project_id"] != settings.project_id
                ):
                    raise DomainError(
                        "MEMORY_SOURCE_REVOKED", "Model context authorization changed"
                    )
                continue
            # This callback is invoked once the provider received the bytes. Its
            # historical receipt survives a subsequent revocation or generation drain.
            prior = conn.execute(
                "SELECT * FROM knowledge.memory_usage_events WHERE run_id=%s AND memory_id=%s "
                "AND stage='retrieved' AND event_key=%s AND binding->>'excerpt_hash'=%s",
                (run_id, mid, note.get("retrieval_event"), digest(note["text"])),
            ).fetchone()
            if not prior:
                raise DomainError(
                    "MEMORY_REQUEST_UNBOUND", "Request has no matching retrieval receipt"
                )
            mem = _readable(conn, run, mid) or {
                "memory_id": mid,
                "summary_hash": prior["content_hash"],
                "lineage_id": None,
                "locator": None,
                "expected": None,
            }
            _event(
                conn,
                run_id,
                run,
                mem,
                "context_injected",
                binding={"sent_hash": request},
                parent=prior,
                call=call,
                request=request,
            )
            for use in getattr(decision, "memory_adoptions", []):
                if use.memory_id != mid or use.tool_index >= len(decision.tool_calls):
                    continue
                tool = decision.tool_calls[use.tool_index]
                parent = conn.execute(
                    "SELECT * FROM knowledge.memory_usage_events WHERE "
                    "call_id=%s AND memory_id=%s AND stage='context_injected' AND parent_id=%s",
                    (call, mid, prior["usage_id"]),
                ).fetchone()
                assert parent
                args_hash = hashlib.sha256(
                    json.dumps(
                        tool.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
                    ).encode()
                ).hexdigest()
                _event(
                    conn,
                    run_id,
                    run,
                    mem,
                    "application_claimed",
                    parent=parent,
                    binding={
                        "args_hash": args_hash,
                        "step": (
                            "read-document"
                            if mem["lineage_id"]
                            and tool.tool == "read_file"
                            and tool.path == mem["locator"]
                            else "unverified"
                        ),
                        "index": use.tool_index,
                        "criterion": mem["expected"],
                        "locator": mem["locator"],
                    },
                )


def assess_actions(conn: Connection, run_id: UUID, store: ArtifactStore) -> None:
    claims = conn.execute(
        "SELECT u.*,t.call_id AS tool_id,t.result_uri,t.evidence_id,t.status AS tool_status,"
        "e.content_hash AS proof_hash,c.quote AS verified_quote,v.passed,v.verdict_id "
        "FROM knowledge.memory_usage_events u JOIN app.usage_calls model ON "
        "model.call_id=u.call_id "
        "JOIN app.repo_tool_calls t ON t.run_id=u.run_id AND t.args_hash=u.binding->>'args_hash' "
        "AND t.step_key=replace(split_part(model.step_key,':retry',1),'reason:', 'tool:')"
        "||':'||(u.binding->>'index') AND t.created_at>=u.recorded_at "
        "LEFT JOIN app.evidence e ON e.evidence_id=t.evidence_id AND e.run_id=t.run_id "
        "LEFT JOIN app.repo_analysis_claims c ON c.run_id=t.run_id AND c.evidence_id=e.evidence_id "
        "AND c.quote=u.binding->>'criterion' JOIN app.verdicts v ON v.run_id=t.run_id "
        "JOIN app.runs r ON r.run_id=v.run_id AND r.report_hash=v.report_hash "
        "WHERE u.stage='application_claimed' AND u.binding->>'step'='read-document' "
        "AND u.run_id=%s AND t.tool='read_file' "
        "AND t.status='succeeded' AND e.evidence_id IS NOT NULL ORDER BY u.usage_id",
        (run_id,),
    ).fetchall()
    if not claims:
        return
    run = run_scope(conn, run_id)
    for claim in claims:
        mem = _readable(conn, run, claim["memory_id"])
        if (
            not mem
            or claim["result_uri"]
            != f"github://{run['repository']}@{run['resolved_commit']}/{mem['locator']}"
        ):
            continue
        binding = {
            **claim["binding"],
            "evidence": str(claim["evidence_id"]),
            "proof": claim["proof_hash"],
            "case_hash": digest([run["repository"], " ".join(run["task"].lower().split())]),
            "verifier": "document-quote-v1",
            "verdict": str(claim["verdict_id"]),
        }
        _event(
            conn,
            run_id,
            run,
            mem,
            "application_verified",
            binding=binding,
            parent=claim,
            action=claim["tool_id"],
        )
        parent = conn.execute(
            "SELECT * FROM knowledge.memory_usage_events WHERE parent_id=%s "
            "AND stage='application_verified' AND action_id=%s",
            (claim["usage_id"], claim["tool_id"]),
        ).fetchone()
        assert parent
        try:
            evidence = store.read(claim["proof_hash"])
        except DomainError:
            outcome = "inconclusive"
        else:
            observed = mem["expected"].encode() in evidence
            outcome = (
                "failure"
                if not observed
                else "success"
                if claim["passed"] and claim["verified_quote"]
                else "inconclusive"
            )
        _event(
            conn,
            run_id,
            run,
            mem,
            "outcome_recorded",
            binding=binding,
            parent=parent,
            action=claim["tool_id"],
            outcome=outcome,
        )


def _support(conn: Connection, lineage: str) -> tuple[list[Row], list[Row]]:
    original = conn.execute(
        "SELECT o.memory_id,s.run_id,s.source_event_id,e.content_hash AS proof,r.task AS task "
        "FROM knowledge.memory_strategy_origins o JOIN knowledge.memory_payloads_v2 p "
        "USING(memory_id) "
        "JOIN knowledge.memory_records m USING(memory_id) JOIN knowledge.memory_source_events s "
        "USING(source_event_id) JOIN app.repo_analysis_runs r ON r.run_id=s.run_id JOIN "
        "app.evidence e "
        "ON e.evidence_id=o.evidence_id WHERE o.lineage_id=%s AND m.status='active' AND "
        "s.outcome='success' "
        "AND NOT EXISTS(SELECT 1 FROM knowledge.memory_source_revocations x WHERE "
        "x.source_event_id="
        "s.source_event_id) ORDER BY m.created_at,m.memory_id",
        (lineage,),
    ).fetchall()
    if not original:
        return [], []
    primary = original[0]
    root = run_scope(conn, primary["run_id"])
    entries = conn.execute(
        "SELECT u.*,s.source_event_id FROM knowledge.memory_usage_events u JOIN "
        "knowledge.memory_strategy_origins o USING(memory_id) JOIN knowledge.memory_records m "
        "USING(memory_id) JOIN knowledge.memory_source_events s ON s.run_id=u.run_id "
        "AND ((s.source_type='verdict' AND s.envelope->>'verdict_id'=u.binding->>'verdict') "
        "OR (s.source_type='coding' AND s.source_event_id::text=u.binding->>'source_event')) "
        "WHERE o.lineage_id=%s AND "
        "m.status='active' AND stage='outcome_recorded' AND NOT EXISTS(SELECT 1 FROM "
        "knowledge.memory_source_revocations x WHERE x.source_event_id=s.source_event_id) "
        "ORDER BY u.usage_id",
        (lineage,),
    ).fetchall()
    # Family and frozen-input aliases are transitive. Collapsing only the
    # first credited row could credit a duplicate when a later retry links two groups.
    links: dict[str, str] = {}

    def group(key: str) -> str:
        links.setdefault(key, key)
        while key != links[key]:
            links[key] = links[links[key]]
            key = links[key]
        return key

    origin_family = str(root["family"])
    original_case = digest([root["repository"], " ".join(primary["task"].lower().split())])
    links[group(original_case)] = group(origin_family)
    for row in entries:
        links[group(row["binding"]["case_hash"])] = group(row["family_id"])
    seen = {group(origin_family)}
    failures = []
    successes = [primary]
    for item in entries:
        family = group(item["family_id"])
        if item["outcome"] == "failure":
            failures.append(item)
        if item["outcome"] == "success" and family not in seen:
            seen.add(family)
            successes.append(item)
    return successes, failures


def _eligibility(
    conn: Connection, settings: Settings, lineage: str
) -> tuple[list[Row], str | None]:
    successes, failures = _support(conn, lineage)
    if (
        failures
        or len(successes) < settings.min_independent_successes
        or (len(successes) - 1 < settings.min_verified_reuse_successes)
    ):
        return successes, None
    return successes, digest(
        [
            lineage,
            [str(s["source_event_id"]) for s in successes],
            [s["usage_id"] for s in successes[1:]],
            "promotion-v1",
            settings.min_independent_successes,
            settings.min_verified_reuse_successes,
        ]
    )


def schedule_promotions(conn: Connection, settings: Settings, run_id: UUID) -> None:
    for row in conn.execute(
        "SELECT DISTINCT o.lineage_id FROM knowledge.memory_usage_events u "
        "JOIN knowledge.memory_strategy_origins o USING(memory_id) WHERE run_id=%s "
        "AND stage='outcome_recorded' ORDER BY o.lineage_id",
        (run_id,),
    ).fetchall():
        lineage = row["lineage_id"]
        conn.execute(
            "SELECT 1 FROM knowledge.memory_strategies WHERE lineage_id=%s FOR UPDATE", (lineage,)
        )
        successes, support = _eligibility(conn, settings, lineage)
        if not support:
            _suspend(conn, lineage)
            continue
        if conn.execute(
            "SELECT 1 FROM knowledge.memory_promotion_attempts WHERE lineage_id=%s "
            "AND status='active'",
            (lineage,),
        ).fetchone():
            continue
        parent = successes[0]
        conn.execute(
            "INSERT INTO knowledge.memory_promotion_attempts(source_episode_id,lineage_id,"
            "support_hash,status) VALUES (%s,%s,%s,'pending_validation') ON CONFLICT DO NOTHING",
            (parent["memory_id"], lineage, support),
        )
        conn.execute(
            "INSERT INTO knowledge.memory_jobs(source_event_id,job_type,input_hash) "
            "VALUES (%s,'promote',%s) ON CONFLICT DO NOTHING",
            (parent["source_event_id"], support),
        )


def _suspend(conn: Connection, lineage: str) -> None:
    conn.execute(
        "WITH paused AS (UPDATE knowledge.memory_promotion_attempts SET status='suspended' "
        "WHERE lineage_id=%s AND status='active' RETURNING child_id) UPDATE "
        "knowledge.memory_records "
        "SET status='stale',stale_at=now(),stale_reason='METHOD_EVIDENCE_CHANGED' "
        "WHERE memory_id IN (SELECT child_id FROM paused) AND status='active'",
        (lineage,),
    )


def promotion_input(settings: Settings, job: Row) -> Row:
    with connect(settings) as conn:
        row = conn.execute(
            "SELECT s.*,p.source_episode_id FROM knowledge.memory_promotion_attempts p "
            "JOIN knowledge.memory_strategies s USING(lineage_id) WHERE p.support_hash=%s "
            "AND (s.project_id,s.repository,s.actor)=(%s,%s,%s)",
            (job["input_hash"], *scope(settings)),
        ).fetchone()
        if not row:
            raise DomainError("PROMOTION_EVIDENCE_CHANGED", "Strategy unavailable")
        successes, support = _eligibility(conn, settings, row["lineage_id"])
        if support != job["input_hash"]:
            raise DomainError("PROMOTION_EVIDENCE_CHANGED", "Candidate eligibility changed")
        return {
            "task": "Induce one bounded document-check method from these independent experiences. "
            "Cite the specific support_event for each step. "
            "Use a supported source fact as purpose. If insufficient return no candidate.",
            "support_cases": [
                {
                    "support_event": str(s["source_event_id"]),
                    "observation": row["expected"],
                    "tool": "read_file",
                    "path": row["locator"],
                    "commit": row["commit_sha"],
                    "receipt": s.get("proof") or s["binding"]["proof"],
                }
                for s in successes
            ],
            "scope": {"repository": row["repository"], "commit": row["commit_sha"]},
            "source_episode_ref": str(row["source_episode_id"]),
            "verifier_capabilities": {
                "operations": {"read_document": "path -> loaded", "find_quote": "literal -> found"},
                "preconditions": ["pinned_version", "document_available"],
                "stop_conditions": ["missing_source", "missing_quote"],
                "success_checks": ["found"],
            },
        }


def replay(method: extraction.Method, files: dict[str, bytes]) -> Row:
    """Execute only pure document operations against one isolated in-memory archive."""
    document = None
    observed: list[Row] = []
    for step in method.steps:
        if step.action == "read_document":
            document = files.get(step.argument)
            observation = "loaded" if document is not None else "missing_source"
        elif step.action == "find_quote" and document is not None:
            observation = "found" if step.argument.encode() in document else "missing_quote"
        else:
            observation = "unhandled_operation"
        observed.append({"step_id": step.step_id, "observed": observation})
        if observation in method.stop_conditions:
            return {"status": "stopped", "observations": observed}
        if observation != step.expected_observation:
            return {"status": "failed", "observations": observed}
    passed = observed and observed[-1]["observed"] in method.success_checks
    return {"status": "passed" if passed else "failed", "observations": observed}


def validate_candidate(
    settings: Settings, job: Row, env: Row, answer: extraction.Extraction
) -> Row:
    """Evaluate a typed recipe against a frozen receipt and a missing-text case outside PG."""
    with connect(settings) as conn:
        strategy = conn.execute(
            "SELECT s.*,p.source_episode_id FROM knowledge.memory_promotion_attempts p "
            "JOIN knowledge.memory_strategies s USING(lineage_id) "
            "WHERE p.support_hash=%s",
            (job["input_hash"],),
        ).fetchone()
        assert strategy
        successes, support = _eligibility(conn, settings, strategy["lineage_id"])
    output: Row = {
        "support_hash": support,
        "candidate_hash": digest(answer.model_dump(mode="json")),
        "evaluation_only": True,
        "verifier": "read-document-replay-v1",
        "checks": [],
    }
    if support != job["input_hash"] or len(answer.candidates) != 1:
        return output
    proposed = answer.candidates[0]
    status, reason = extraction.admission(proposed, env)
    if status != "pending_validation" or reason != "PROMOTION_REQUIRED" or proposed.method is None:
        return output
    method = proposed.method
    capabilities = env["verifier_capabilities"]
    supported_events = {str(s["source_event_id"]) for s in successes}
    expected = strategy["expected"]
    allowed_steps = {
        "read_document": (strategy["locator"], "loaded"),
        "find_quote": (expected, "found"),
    }
    if (
        method.purpose not in {f.claim for f in proposed.facts}
        or set(method.preconditions) != set(capabilities["preconditions"])
        or set(method.stop_conditions) != set(capabilities["stop_conditions"])
        or set(method.success_checks) != {"found"}
        or len({s.step_id for s in method.steps}) != len(method.steps)
        or any(
            step.source_event not in supported_events
            or (step.argument, step.expected_observation) != allowed_steps.get(step.action)
            for step in method.steps
        )
    ):
        output["reason"] = "METHOD_OUTSIDE_EVIDENCE"
        return output
    store = ArtifactStore(settings.artifact_root)
    for s in successes:
        proof = s.get("proof") or s["binding"]["proof"]
        replay_result = replay(method, {strategy["locator"]: store.read(proof)})
        output["checks"].append({"case": proof, **replay_result})
        if replay_result["status"] != "passed":
            return output
    negative_input = b""
    for case, files in (
        ("missing_document", {}),
        ("missing_quote", {strategy["locator"]: negative_input}),
    ):
        replay_result = replay(method, files)
        output["checks"].append({"case": case, **replay_result})
        if replay_result["status"] != "stopped":
            return output
    payload = {
        **proposed.method.model_dump(),
        "scope": {
            "project": strategy["project_id"],
            "repository": strategy["repository"],
            "commit": strategy["commit_sha"],
        },
        "source_episode_refs": [str(strategy["source_episode_id"])],
        "support_event_refs": [str(s["source_event_id"]) for s in successes],
        "counterevidence_refs": [],
        "strategy_lineage_id": strategy["lineage_id"],
    }
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    output.update(payload=payload, artifact=store.put(data), byte_count=len(data))
    return output


def admit_promotion(
    conn: Connection,
    settings: Settings,
    job: Row,
    row: Row,
    env: Row,
    answer: extraction.Extraction,
    validation: Row,
) -> None:
    attempt = conn.execute(
        "SELECT p.*,s.lineage_id FROM knowledge.memory_promotion_attempts p JOIN "
        "knowledge.memory_strategies s USING(lineage_id) WHERE p.support_hash=%s FOR UPDATE OF s,p",
        (job["input_hash"],),
    ).fetchone()
    if not attempt or _eligibility(conn, settings, attempt["lineage_id"])[1] != job["input_hash"]:
        raise DomainError("PROMOTION_EVIDENCE_CHANGED", "Support set changed during generation")
    candidate_hash = digest(answer.model_dump(mode="json"))
    conn.execute(
        "UPDATE knowledge.memory_promotion_attempts SET candidate=%s,candidate_hash=%s,"
        "validation_receipts=%s WHERE attempt_id=%s",
        (Jsonb(answer.model_dump()), candidate_hash, Jsonb(validation), attempt["attempt_id"]),
    )
    if validation["candidate_hash"] != candidate_hash or not validation.get("artifact"):
        return
    if conn.execute(
        "SELECT 1 FROM knowledge.memory_promotion_attempts WHERE lineage_id=%s AND status='active'",
        (attempt["lineage_id"],),
    ).fetchone():
        return
    artifact = validation["artifact"]
    conn.execute(
        "INSERT INTO app.artifacts VALUES (%s,%s,now()) ON CONFLICT DO NOTHING",
        (artifact, validation["byte_count"]),
    )
    draft = MemoryDraft(
        memory_kind="procedural",
        project_id=row["project_id"],
        repository=row["repository"],
        actor=row["actor"],
        scope="commit",
        commit=row["commit_sha"],
        summary_hash=artifact,
        subject_key="method:" + attempt["lineage_id"] + ":" + candidate_hash[:12],
        detail=ProceduralDetail(task_key=attempt["lineage_id"], recipe_hash=artifact),
        verification_status="supported",
        artifact_hashes=[artifact],
    )
    child = uuid4()
    MemoryStore(settings)._insert(conn, child, draft)
    candidate = conn.execute(
        "INSERT INTO knowledge.memory_candidates(job_id,ordinal,payload,status) "
        "VALUES(%s,0,%s,'accepted') RETURNING candidate_id",
        (job["job_id"], Jsonb(validation["payload"])),
    ).fetchone()
    assert candidate
    conn.execute(
        "INSERT INTO knowledge.memory_payloads_v2 VALUES (%s,%s,%s,%s)",
        (child, candidate["candidate_id"], row["source_event_id"], Jsonb(validation["payload"])),
    )
    conn.execute(
        "UPDATE knowledge.memory_promotion_attempts SET status='active',child_id=%s "
        "WHERE attempt_id=%s",
        (child, attempt["attempt_id"]),
    )


def lineage(settings: Settings, memory_id: UUID) -> Row:
    with connect(settings) as conn:
        row = conn.execute(
            "SELECT m.memory_id,coalesce(o.lineage_id,p.lineage_id) AS lineage_id "
            "FROM knowledge.memory_records m LEFT JOIN knowledge.memory_strategy_origins o "
            "USING(memory_id) LEFT JOIN knowledge.memory_promotion_attempts p ON "
            "p.child_id=m.memory_id WHERE m.memory_id=%s AND (project_id,repository,actor)="
            "(%s,%s,%s)",
            (memory_id, *scope(settings)),
        ).fetchone()
        if not row:
            raise DomainError("MEMORY_NOT_FOUND", "Memory is unreadable", 404)
        successes, failures = _support(conn, row["lineage_id"])
        return {
            "memory_id": str(memory_id),
            "lineage_id": row["lineage_id"],
            "independent_successes": len(successes),
            "verified_reuse_successes": max(0, len(successes) - 1),
            "counterevidence_count": len(failures),
            "usage": conn.execute(
                "SELECT stage,outcome,count(*) AS count FROM knowledge.memory_usage_events "
                "WHERE memory_id=%s GROUP BY stage,outcome",
                (memory_id,),
            ).fetchall(),
        }
