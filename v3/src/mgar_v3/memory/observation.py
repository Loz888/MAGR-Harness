"""Resolve authorized host results and bounded immutable evidence."""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from mgar_v3.domain import DomainError, digest
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.general_agent.contracts import OutcomeVerificationReceipt
from mgar_v3.memory import jobs
from mgar_v3.memory.write import contains_memory_secret, unsafe_memory_text
from mgar_v3.settings import Settings


def snapshot(conn: jobs.Connection, settings: Settings, source: UUID) -> dict[str, Any]:
    row = jobs.source(conn, {"source_event_id": source}, settings)
    facts: list[dict[str, Any]] = []
    if row["run_id"]:
        run = conn.execute(
            "SELECT r.status,r.execution_epoch,r.execution_mode,r.input_revision,r.graph_version,"
            "r.report_hash,m.policy_version,m.mandate_id,t.thread_id,a.authorization_hash,"
            "a.profile_hash,a.resolved_commit,left(a.task,440) task_objective FROM app.runs r "
            "JOIN app.tickets k USING(ticket_id) JOIN app.threads t USING(thread_id) "
            "JOIN app.mandates m USING(mandate_id) LEFT JOIN "
            "app.repo_analysis_runs a USING(run_id) "
            "JOIN knowledge.memory_observation_fences f "
            "ON f.source_event_id=%s AND (f.run_id,f.ticket_id,f.execution_epoch,f.input_revision,"
            "f.execution_mode,f.graph_version,f.mandate_id,f.policy_version,f.authority_digest)="
            "(r.run_id,r.ticket_id,r.execution_epoch,r.input_revision,r.execution_mode,"
            "r.graph_version,m.mandate_id,m.policy_version,encode(sha256(convert_to(m.scope::text,"
            "'UTF8')),'hex')) AND (a.authorization_hash,a.profile_hash,a.resolved_commit) "
            "IS NOT DISTINCT FROM (f.repo_authorization_hash,f.repo_profile_hash,f.repo_commit) "
            "WHERE r.run_id=%s AND r.ticket_id=%s AND "
            "(t.project_id,t.repository,m.actor)=(%s,%s,%s) AND m.project_id=t.project_id",
            (source, row["run_id"], row["ticket_id"], *jobs.scope(settings)),
        ).fetchone()
        if not run or run["status"] not in {"succeeded", "failed"}:
            raise DomainError("MEMORY_SOURCE_FENCED", "Source is not the authorized terminal run")
        if row["source_type"] == "verdict":
            if (
                row["report_hash"] != run["report_hash"]
                or row["envelope"]["input_revision"] != run["input_revision"]
                or (run["resolved_commit"] and run["resolved_commit"] != row["commit_sha"])
            ):
                raise DomainError("MEMORY_SOURCE_CHANGED", "Report or input revision changed")
            if row["outcome"] == "success" and run["status"] != "succeeded":
                raise DomainError("MEMORY_SOURCE_CHANGED", "Result is inconsistent with verifier")
            facts = conn.execute(
                "SELECT c.evidence_id,c.quote,c.start_line,c.end_line,e.content_hash,e.source_uri,"
                "e.source_version,e.run_id,e.project_id,t.result_hash,t.result_uri,t.result_version,t.tool,"
                "t.status FROM app.repo_analysis_claims c LEFT JOIN "
                "app.evidence e USING(evidence_id) "
                "LEFT JOIN app.repo_tool_calls t ON t.call_id=e.tool_call_id AND t.run_id=e.run_id "
                "AND t.evidence_id=e.evidence_id WHERE c.run_id=%s ORDER BY c.claim_id LIMIT 65",
                (row["run_id"],),
            ).fetchall()
            prefix = f"github://{row['repository']}@{row['commit_sha']}/"
            if len(facts) > 64 or any(
                f["status"] != "succeeded"
                or f["run_id"] != row["run_id"]
                or f["project_id"] != row["project_id"]
                or f["result_uri"] != f["source_uri"]
                or f["source_version"] != f["result_version"]
                or not (
                    f["source_uri"].startswith(prefix)
                    or (
                        re.fullmatch(
                            re.escape(f"github://{row['repository']}/")
                            + r"(issues?|pull)/[1-9][0-9]*",
                            f["source_uri"],
                        )
                        and f["source_version"] == f["content_hash"]
                    )
                )
                for f in facts
            ):
                raise DomainError(
                    "MEMORY_EVIDENCE_CHANGED", "Tool origin, evidence hash or version mismatch"
                )
        context = {k: str(v) if isinstance(v, UUID) else v for k, v in run.items()}
    else:
        if row["source_type"] != "general":
            raise DomainError("MEMORY_SOURCE_DENIED", "A task or run is required", 403)
        revision = conn.execute(
            "SELECT version,plan_version,spec FROM app.general_task_revisions "
            "WHERE task_id=%s AND revision=%s",
            (row["envelope"]["task_id"], row["envelope"]["revision"]),
        ).fetchone()
        assert revision
        criteria = {
            c["id"]: {"digest": digest(c), "deliverables": c["deliverable_ids"]}
            for c in revision["spec"]["success_criteria"]
        }
        context = {
            "spec_digest": digest(revision["spec"]),
            "plan_version": revision["plan_version"],
            "verification_version": revision["version"] - 1,
            "criteria": criteria,
            "receipts": row["envelope"]["outcome"]["evidence"],
            "deliverables": row["envelope"]["outcome"]["deliverables"],
            "execution_mode": "host",
            "input_revision": row["envelope"]["revision"],
            "graph_version": "general-outcome-v1",
            "execution_epoch": None,
            "status": "completed",
        }
    evidence = [{k: str(v) if isinstance(v, UUID) else v for k, v in f.items()} for f in facts]
    metadata = {
        "source_event_id": str(source),
        "source_type": row["source_type"],
        "source_hash": row["source_hash"],
        "project_id": row["project_id"],
        "repository": row["repository"],
        "actor": row["actor"],
        "commit": row["commit_sha"],
        "run_id": str(row["run_id"]) if row["run_id"] else None,
        "ticket_id": str(row["ticket_id"]) if row["ticket_id"] else None,
        "task_id": row["envelope"].get("task_id"),
        "result_hash": row["report_hash"] or digest(row["envelope"]),
        "schema_version": "memory-observation-v1",
        "artifact_formats": {"summary": "utf8-v1", "recipe": "canonical-json-v1"},
        "occurred_at": row["created_at"].isoformat(),
        "outcome": row["outcome"],
        **context,
        "evidence": evidence,
    }
    return {"row": row, "metadata": metadata, "fingerprint": digest(metadata)}


def fields(observation: dict[str, Any], store: ArtifactStore) -> dict[str, str]:
    row = observation["row"]
    metadata = observation["metadata"]
    subject = metadata["run_id"] or metadata["task_id"]
    result = {
        "host_status": (
            f"{row['source_type']} recorded {row['outcome']} for {row['repository']} "
            f"on {subject} with result {metadata['result_hash']}."
        )
    }
    if metadata.get("task_objective"):
        objective = metadata["task_objective"]
        result["task_context"] = "User-requested task (unverified input): " + objective
    if row["source_type"] == "verdict":
        result["report"] = store.read(row["report_hash"]).decode()
        for ref in metadata["evidence"]:
            blob = store.read(ref["content_hash"]).decode()
            lines = blob.splitlines()
            start, end = ref["start_line"], ref["end_line"]
            visible = (
                store.read(ref["result_hash"]).decode()
                if ref["result_hash"] != ref["content_hash"]
                else blob
            )
            if (
                not 1 <= start <= end <= len(lines)
                or ref["quote"] not in "\n".join(lines[start - 1 : end])
                or ref["quote"] not in visible
            ):
                raise DomainError(
                    "MEMORY_EVIDENCE_CHANGED", "Quote does not match its source lines"
                )
            key = "evidence:" + ref["evidence_id"]
            result[key] = (result.get(key, "") + "\n" + ref["quote"]).strip()
    elif row["source_type"] == "coding":
        from mgar_v3.memory.coding import source_fields

        result.update(source_fields(row, store))
    elif row["source_type"] in ("repair_receipt", "publication_receipt"):
        from mgar_v3.memory.workbench import receipt_fields

        result.update(receipt_fields(row, store))
    elif row["source_type"] == "general":
        outcome = row["envelope"]["outcome"]
        result["outcome_summary"] = outcome["summary"]
        for item in outcome["deliverables"]:
            store.read(item["sha256"])
        deliverables = {d["deliverable_id"]: d["sha256"] for d in outcome["deliverables"]}
        if {e["criterion_id"] for e in outcome["evidence"]} != set(metadata["criteria"]):
            raise DomainError("MEMORY_EVIDENCE_CHANGED", "General task criteria changed")
        for ref in outcome["evidence"]:
            raw = store.read(ref["receipt_sha256"])
            receipt = OutcomeVerificationReceipt.model_validate_json(raw)
            criterion = metadata["criteria"][ref["criterion_id"]]
            if (
                str(receipt.task_id) != metadata["task_id"]
                or receipt.task_revision != metadata["input_revision"]
                or receipt.plan_version != metadata["plan_version"]
                or receipt.verification_version != metadata["verification_version"]
                or receipt.criterion_id != ref["criterion_id"]
                or receipt.criterion_sha256 != criterion["digest"]
                or {d.deliverable_id: d.sha256 for d in receipt.deliverables}
                != {key: deliverables.get(key) for key in criterion["deliverables"]}
            ):
                raise DomainError("MEMORY_EVIDENCE_CHANGED", "General receipt or scope changed")
            for h in receipt.evidence_sha256:
                store.read(h)
            result["receipt:" + ref["criterion_id"]] = raw.decode()
    else:
        raise DomainError("MEMORY_SOURCE_UNSUPPORTED", "Source has no verified result")
    if sum(len(v.encode()) for v in result.values()) > 65536:
        raise DomainError("MEMORY_SOURCE_TOO_LONG", "Observation exceeds the reviewed input bound")
    if any(contains_memory_secret(v) or unsafe_memory_text(v) for v in result.values()):
        raise DomainError("MEMORY_SOURCE_QUARANTINED", "Restricted source withheld")
    return result
