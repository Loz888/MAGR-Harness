"""Engineering references for durable Coding requests, bound to their Engine task."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from mgar_v3.context.compactor import estimate_tokens
from mgar_v3.domain import DomainError, digest
from mgar_v3.harness.contracts import ModelMessage, ModelResponse, TaskBinding
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.write import contains_memory_secret, unsafe_memory_text

if TYPE_CHECKING:
    from mgar_v3.coordination.engine import Connection
    from mgar_v3.harness.store import HarnessStore

MESSAGE_NAME = "magr_memory_references"
Row = dict[str, Any]


def _scope_allowed(store: HarnessStore, row: Row) -> bool:
    # Managed-member sessions share an operator principal. They need a separate
    # membership namespace before they can consume that principal's engineering notes.
    if (
        row["actor"] not in store.engine.settings.allowed_actors
        or row["project_id"] != store.engine.settings.project_id
        or not re.fullmatch(r"[a-f0-9]{40}", str(row["registration"].get("base_commit") or ""))
        or row["request"].get("product_membership_id")
        or row["experiment_id"] is not None
        or row["evaluation_profile"] is not None
    ):
        return False
    raw = row["request"].get("general_dispatch")
    if raw:
        from mgar_v3.general_agent.coding_executor_contract import CodingDispatch

        try:
            task = CodingDispatch.model_validate(raw).require_current(store.engine)
        except (DomainError, ValueError):
            return False
        return (
            task.owner_user_id is None
            and task.membership_id is None
            and task.project_id == row["workspace_id"]
        )
    return True


def _chunks(conn: Connection, row: Row, refs: list[Row]) -> dict[str, Row]:
    if not refs:
        return {}
    namespace = ["engineering", row["project_id"], row["repository"].lower(), row["actor"]]
    mode = "live" if row["request"].get("mode") == "live" else "fixture"
    records = conn.execute(
        "SELECT m.memory_id,m.summary_hash,c.content_hash,left(c.body,300) AS excerpt,"
        "m.evidence_ids,m.artifact_hashes,m.commit_sha,d.version,s.source_mode,"
        "ARRAY(SELECT DISTINCT e.source_uri FROM app.evidence e JOIN app.runs r USING(run_id) "
        "JOIN app.tickets k USING(ticket_id) JOIN app.threads t USING(thread_id) "
        "JOIN app.mandates a USING(mandate_id) WHERE m.evidence_ids ? e.evidence_id::text AND "
        "(e.project_id,t.project_id,t.repository,a.actor)=(m.project_id,m.project_id,"
        "m.repository,m.actor) ORDER BY e.source_uri) AS source_uris "
        "FROM jsonb_to_recordset(%s) h(memory_id uuid,generation uuid,ordinal int,chunk_hash text) "
        "JOIN knowledge.memory_search_chunks c ON (c.memory_id,c.generation_id,c.ordinal,"
        "c.content_hash)=(h.memory_id,h.generation,h.ordinal,h.chunk_hash) "
        "JOIN knowledge.memory_index_generations g ON g.generation_id=c.generation_id "
        "JOIN knowledge.memory_search_documents d ON (d.generation_id,d.memory_id)="
        "(c.generation_id,c.memory_id) JOIN knowledge.memory_index_sources s "
        "ON (s.namespace,s.memory_id,s.version)=(g.namespace,c.memory_id,d.version) "
        "JOIN knowledge.memory_records m ON m.memory_id=s.memory_id WHERE g.namespace=%s "
        "AND g.state='active' AND s.source_mode=%s AND m.status='active' AND "
        "(s.commit_sha IS NULL OR s.commit_sha=%s)",
        (Jsonb(refs), Jsonb(namespace), mode, row["registration"]["base_commit"]),
    ).fetchall()
    return {str(item["memory_id"]): item for item in records}


def references(store: HarnessStore, task: TaskBinding, budget: int) -> ModelMessage | None:
    row = store.guard(task.task_id, task.execution_epoch)
    if (
        not store.engine.settings.memory_intelligence_enabled
        or budget < 64
        or not _scope_allowed(store, row)
    ):
        return None
    settings = store.engine.settings.model_copy(
        update={"repository": row["repository"].lower(), "local_actor": row["actor"]}
    )
    index = IndexService(settings, engine=store.engine)
    try:
        if not index.status()["generation_id"]:
            return None
        result = index.search_engineering(
            task.objective,
            commit=task.base_commit,
            current_only=True,
            execution_mode="live" if row["request"].get("mode") == "live" else "fixture",
        )
    except (DomainError, psycopg.Error, OSError) as exc:
        with store.engine.transaction() as conn:
            reason = exc.code if isinstance(exc, DomainError) else type(exc).__name__
            store.engine._event(conn, task.run_id, "memory_retrieval_unavailable", reason=reason)
        return None
    selected: list[Row] = []
    message = None
    memory_limit = min(settings.memory_context_tokens, budget, result["planner"]["context_tokens"])
    with store.engine.transaction() as conn:
        row = store._guard(conn, task.task_id, task.execution_epoch)
        refs = [
            {
                "memory_id": str(hit["memory_id"]),
                "generation": result["generation_id"],
                "ordinal": hit["ordinal"],
                "chunk_hash": hit["content_hash"],
            }
            for hit in result["hits"]
        ]
        chunks = _chunks(conn, row, refs)
        for ref in refs:
            chunk = chunks.get(ref["memory_id"])
            if chunk is None:
                continue
            binding = {**ref, "query_hash": digest(task.objective)}
            event_key = digest([str(task.run_id), "retrieved", binding])
            binding.update(context_token_limit=memory_limit, actual_mode=result["actual_mode"])
            conn.execute(
                "INSERT INTO knowledge.memory_usage_events(memory_id,content_hash,family_id,"
                "run_id,stage,binding,event_key) VALUES(%s,%s,%s,%s,'retrieved',%s,%s) "
                "ON CONFLICT(event_key) DO NOTHING",
                (
                    UUID(ref["memory_id"]),
                    chunk["summary_hash"],
                    str(row["request"].get("product_session_id") or row["thread_id"]),
                    task.run_id,
                    Jsonb(binding),
                    event_key,
                ),
            )
            excerpt = chunk["excerpt"]
            if unsafe_memory_text(excerpt) or contains_memory_secret(excerpt):
                continue
            note = {
                **ref,
                "excerpt": excerpt,
                "retrieval_event": event_key,
                "version": chunk["version"],
                "commit": chunk["commit_sha"],
                "source_mode": chunk["source_mode"],
                "evidence_ids": chunk["evidence_ids"],
                "source_uris": chunk["source_uris"],
                "artifact_hashes": chunk["artifact_hashes"],
            }
            trial = ModelMessage(
                role="user",
                name=MESSAGE_NAME,
                content=json.dumps(
                    {
                        "reference_only": True,
                        "records": [*selected, note],
                        "adoption_format": "When using a record for a tool call, optionally return "
                        'assistant text {"memory_adoptions":'
                        '[{"memory_id":"...","tool_call_id":"..."}]}'
                        " alongside the actual tool call.",
                    },
                    ensure_ascii=False,
                ),
            )
            if estimate_tokens(trial) <= memory_limit:
                selected.append(note)
                message = trial
    return message


def check_dispatch(store: HarnessStore, conn: Connection, row: Row, intent: Row) -> None:
    for msg in intent.get("messages", []):
        if msg.get("name") != MESSAGE_NAME:
            continue
        if (
            not store.engine.settings.memory_intelligence_enabled
            or not _scope_allowed(store, row) or msg["role"] != "user"
        ):
            raise DomainError("MEMORY_SCOPE_DENIED", "Coding memory scope changed", 403)
        refs = json.loads(msg["content"])["records"]
        chunks = _chunks(conn, row, refs)
        for ref in refs:
            chunk = chunks.get(ref["memory_id"])
            if chunk is None or chunk["excerpt"] != ref["excerpt"]:
                raise DomainError("MEMORY_SOURCE_REVOKED", "Coding reference changed", 409)


def effective_dispatch(store: HarnessStore, conn: Connection, row: Row, intent: Row) -> Row:
    messages = intent.get("messages", [])
    if not any(message.get("name") == MESSAGE_NAME for message in messages):
        return intent
    try:
        with conn.transaction():
            check_dispatch(store, conn, row, intent)
    except (DomainError, psycopg.Error, OSError) as exc:
        if isinstance(exc, DomainError) and exc.code not in {
            "MEMORY_SOURCE_REVOKED", "MEMORY_SCOPE_DENIED",
        }:
            raise
        return {**intent, "messages": [m for m in messages if m.get("name") != MESSAGE_NAME]}
    return intent


def record_delivery(conn: Connection, row: Row, op: Row, response: ModelResponse) -> None:
    claims = []
    if response.tool_calls and len(response.text) <= 8000:
        try:
            declaration = json.loads(response.text)
        except (ValueError, RecursionError):
            declaration = None
        if isinstance(declaration, dict) and isinstance(declaration.get("memory_adoptions"), list):
            claims = declaration["memory_adoptions"][:32]
    for msg in op["intent"].get("messages", []):
        if msg.get("name") != MESSAGE_NAME:
            continue
        for ref in json.loads(msg["content"])["records"]:
            key = digest(["context_injected", str(op["model_call_id"]), ref["retrieval_event"]])
            conn.execute(
                "INSERT INTO knowledge.memory_usage_events(memory_id,content_hash,family_id,"
                "run_id,request_hash,call_id,parent_id,stage,event_key,binding) SELECT memory_id,"
                "content_hash,family_id,run_id,%s,%s,usage_id,'context_injected',%s,%s "
                "FROM knowledge.memory_usage_events WHERE run_id=%s AND memory_id=%s "
                "AND event_key=%s AND stage='retrieved' ON CONFLICT(event_key) DO NOTHING",
                (
                    op.get("dispatched_request_hash") or op["request_hash"],
                    op["model_call_id"],
                    key,
                    Jsonb({"operation": op["operation_id"]}),
                    row["run_id"],
                    UUID(ref["memory_id"]),
                    ref["retrieval_event"],
                ),
            )

            for index, tool in enumerate(response.tool_calls):
                if {"memory_id": ref["memory_id"], "tool_call_id": tool.call_id} not in claims:
                    continue
                prefix, marker, attempt = op["operation_id"].rpartition(":model:")
                if not marker or not attempt.isdecimal() or prefix != row["task_id"][:60]:
                    continue
                binding = {
                    "tool": tool.model_dump(mode="json"),
                    "tree": op["intent"]["workspace_tree"],
                    "tool_operation": f"{prefix}:tool:{attempt}:{index + 1}",
                    "generation": ref["generation"],
                    "ordinal": ref["ordinal"],
                    "chunk_hash": ref["chunk_hash"],
                }
                conn.execute(
                    "INSERT INTO knowledge.memory_usage_events(memory_id,content_hash,family_id,"
                    "run_id,request_hash,call_id,parent_id,stage,event_key,binding) "
                    "SELECT memory_id,content_hash,family_id,run_id,request_hash,call_id,usage_id,"
                    "'application_claimed',%s,%s FROM knowledge.memory_usage_events "
                    "WHERE event_key=%s ON CONFLICT(event_key) DO NOTHING",
                    (digest([key, "claimed", index]), Jsonb(binding), key),
                )


def capture_outcome(
    store: HarnessStore, conn: Connection, row: Row, status: str, result_hash: str, tree: str
) -> None:
    # The parent GeneralTask verifier emits its own revision-bound completion.
    # An internal Coding child cannot also count as an independent observation.
    if row["request"].get("general_dispatch"):
        return
    if (
        status not in {"completed", "failed"}
        or not _scope_allowed(store, row)
        or not row["request"].get("objective")
    ):
        return
    conn.execute(
        "INSERT INTO knowledge.memory_source_events(source_key,source_type,project_id,"
        "repository,actor,task_family_id,run_id,ticket_id,commit_sha,report_hash,outcome,envelope) "
        "VALUES(%s,'coding',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(source_key) DO NOTHING",
        (
            "coding:" + str(row["run_id"]) + ":" + result_hash,
            row["project_id"],
            row["repository"].lower(),
            row["actor"],
            str(row["request"].get("product_session_id") or row["thread_id"]),
            row["run_id"],
            row["ticket_id"],
            row["registration"]["base_commit"],
            result_hash,
            "success" if status == "completed" else "failure",
            Jsonb(
                {
                    "task_id": row["task_id"],
                    "public_status": status,
                    "tree": tree,
                    "objective": row["request"]["objective"],
                }
            ),
        ),
    )


def verify_source(conn: Connection, row: Row) -> None:
    proof = conn.execute(
        "SELECT 1 FROM app.harness_tasks h JOIN app.runs r USING(run_id) JOIN app.tickets k "
        "USING(ticket_id) JOIN app.threads t USING(thread_id) "
        "JOIN app.mandates m USING(mandate_id) "
        "WHERE h.run_id=%s AND h.task_id=%s AND h.public_status=%s AND h.tree_hash=%s "
        "AND h.result_hash=%s AND h.result_hash=r.report_hash AND r.status=%s "
        "AND h.registration->>'base_commit'=%s AND r.ticket_id=%s "
        "AND COALESCE(NULLIF(h.request->>'product_session_id',''),t.thread_id::text)=%s "
        "AND (t.project_id,lower(t.repository),m.actor)=(%s,%s,%s) AND m.project_id=t.project_id "
        "AND h.actor=m.actor AND lower(h.repository)=lower(t.repository) "
        "AND h.experiment_id IS NULL AND h.evaluation_profile IS NULL "
        "AND NULLIF(h.request->>'product_membership_id','') IS NULL "
        "AND h.request->>'general_dispatch' IS NULL",
        (
            row["run_id"],
            row["envelope"]["task_id"],
            row["envelope"]["public_status"],
            row["envelope"]["tree"],
            row["report_hash"],
            "succeeded" if row["outcome"] == "success" else "failed",
            row["commit_sha"],
            row["ticket_id"],
            row["task_family_id"],
            row["project_id"],
            row["repository"],
            row["actor"],
        ),
    ).fetchone()
    if not proof:
        raise DomainError("MEMORY_SOURCE_CHANGED", "Coding completion no longer matches")


def source_fields(row: Row, artifacts: Any) -> Row:
    from mgar_v3.harness.result_artifacts import load_result

    raw = artifacts.read(row["report_hash"])
    data = json.loads(raw)
    if isinstance(data, dict) and "__harness_result_cas__" in data:
        data = load_result(artifacts, raw, row["envelope"]["task_id"], str(row["run_id"]))
    fields = {
        "terminal_status": row["envelope"]["public_status"],
        "tested_tree": row["envelope"]["tree"],
    }
    if isinstance(data, dict):
        for key in ("summary", "verification", "unresolved"):
            if data.get(key):
                fields[key] = (
                    data[key]
                    if isinstance(data[key], str)
                    else json.dumps(data[key], ensure_ascii=False, sort_keys=True)
                )
    return fields


def assess_source(conn: Connection, row: Row, artifacts: Any) -> None:
    claims = conn.execute(
        "SELECT u.*,o.receipt,o.result_hash,o.reservation_id,o.execution_epoch,"
        "t.workspace_id,s.expected,s.locator FROM knowledge.memory_usage_events u "
        "JOIN app.harness_tasks t ON t.run_id=u.run_id JOIN app.harness_operations o "
        "ON o.run_id=t.run_id AND o.operation_id=u.binding->>'tool_operation' AND "
        "o.intent=u.binding->'tool' JOIN knowledge.memory_strategy_origins origin USING(memory_id) "
        "JOIN knowledge.memory_strategies s USING(lineage_id) "
        "JOIN knowledge.memory_index_sources v ON v.memory_id=u.memory_id AND "
        "v.namespace=jsonb_build_array('engineering',s.project_id,s.repository,s.actor) "
        "WHERE u.run_id=%s AND u.stage='application_claimed' AND o.kind='tool' AND "
        "o.state='known' AND o.read_only AND o.created_at>=u.recorded_at AND "
        "o.intent->>'name'='read_file' AND "
        "o.intent->'arguments'=jsonb_build_object('path',s.locator) "
        "AND (s.project_id,s.repository,s.actor,s.commit_sha)=(%s,%s,%s,%s)",
        (row["run_id"], row["project_id"], row["repository"], row["actor"], row["commit_sha"]),
    ).fetchall()
    for claim in claims:
        receipt = claim["receipt"]
        artifact = receipt.get("data", {}).get("artifact", {})
        expected_ref = {
            "schema_version": "harness-context-reference-v2",
            "run_id": str(row["run_id"]),
            "task_id": row["envelope"]["task_id"],
            "workspace_id": claim["workspace_id"],
            "actor": row["actor"],
            "path": claim["locator"],
            "canonical_path": claim["locator"],
            "base_commit": row["commit_sha"],
            "kind": "source",
            "complete": True,
            "execution_epoch": claim["execution_epoch"],
            "tree": claim["binding"]["tree"],
        }
        if (
            receipt.get("status") != "ok"
            or not isinstance(artifact, dict)
            or any(artifact.get(k) != v for k, v in expected_ref.items())
            or artifact.get("repository", "").lower() != row["repository"]
            or receipt["call_id"] != claim["binding"]["tool"]["call_id"]
        ):
            continue
        from mgar_v3.harness.result_artifacts import load_result

        archived = load_result(
            artifacts,
            artifacts.read(claim["result_hash"]),
            row["envelope"]["task_id"],
            str(row["run_id"]),
        )
        if archived != receipt:
            continue
        # The tool journals the original bytes followed by a display trailer. A paged
        # or clipped result cannot attest to the full file under its original digest.
        length = artifact.get("retained_bytes")
        if type(length) is not int or not 0 <= length <= artifacts.max_bytes:
            continue
        proof = receipt["content"].encode()[:length]
        if len(proof) != length or hashlib.sha256(proof).hexdigest() != artifact["artifact_hash"]:
            continue
        # The immutable, hash-checked tool receipt already archives these exact bytes.
        observed = claim["expected"].encode() in proof
        binding = {
            "source_event": str(row["source_event_id"]),
            "proof": artifact["artifact_hash"],
            "receipt": claim["result_hash"],
            "locator": claim["locator"],
            "criterion": claim["expected"],
            "verifier": "coding-document-quote-v1",
            "tree": artifact["tree"],
            "case_hash": digest(
                [row["repository"], " ".join(row["envelope"]["objective"].lower().split())]
            ),
        }
        parent = claim["usage_id"]
        for stage, outcome in (
            ("application_verified", None),
            ("outcome_recorded", "success" if observed else "failure"),
        ):
            key = digest([claim["event_key"], stage, claim["result_hash"]])
            conn.execute(
                "INSERT INTO knowledge.memory_usage_events(memory_id,content_hash,family_id,run_id,"
                "request_hash,call_id,harness_action_id,parent_id,stage,binding,event_key,outcome) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (
                    claim["memory_id"],
                    claim["content_hash"],
                    claim["family_id"],
                    claim["run_id"],
                    claim["request_hash"],
                    claim["call_id"],
                    claim["reservation_id"],
                    parent,
                    stage,
                    Jsonb(binding),
                    key,
                    outcome,
                ),
            )
            saved = conn.execute(
                "SELECT usage_id FROM knowledge.memory_usage_events WHERE event_key=%s", (key,)
            ).fetchone()
            assert saved
            parent = saved["usage_id"]
