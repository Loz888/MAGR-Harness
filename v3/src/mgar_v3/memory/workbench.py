"""Receipt-only workbench sources and live authorization for a saved UI snapshot."""

from __future__ import annotations

import json
from uuid import UUID

from mgar_v3.domain import DomainError
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory.jobs import Connection, Row, connect
from mgar_v3.memory.usage import readable_hit, run_scope
from mgar_v3.settings import Settings


def check_source(conn: Connection, row: Row) -> None:
    env = row["envelope"]
    if row["source_type"] == "repair_receipt":
        record = conn.execute(
            "SELECT e.status,e.payload,w.repository FROM app.workbench_events e JOIN "
            "app.workbench_tasks w USING(task_id) WHERE e.task_id=%s AND seq=%s "
            "AND e.kind='repair.outcome'",
            (env["task_id"], env["seq"]),
        ).fetchone()
        matches = (
            record
            and record["payload"].get("receipts", []) == env["receipts"]
            and record["payload"].get("finding_id") == env["finding"]
        )
    else:
        record = conn.execute(
            "SELECT p.status,p.external_id,p.proposal_id,p.payload_hash,p.repository FROM "
            "app.workbench_publications p WHERE p.task_id=%s AND p.publication_id=%s",
            (env["task_id"], env["publication_id"]),
        ).fetchone()
        matches = record and all(
            record[k] == env[k] for k in ("payload_hash", "proposal_id", "external_id")
        )
    if (
        not matches
        or not record
        or record["repository"] != row["repository"]
        or record["status"] != env["status"]
    ):
        raise DomainError("MEMORY_SOURCE_CHANGED", "Workbench receipt is no longer current")


def receipt_fields(row: Row, store: ArtifactStore) -> dict[str, str]:
    env = row["envelope"]
    fields = {"recorded_status": env["status"]}
    if row["source_type"] == "publication_receipt":
        fields["proposal_id"] = env["proposal_id"]
        if env["external_id"]:
            fields["external_id"] = env["external_id"]
        return fields
    for i, ref in enumerate(env["receipts"]):
        h = ref.get("artifact_hash")
        if h:
            proof = json.loads(store.read(h))
            if not isinstance(proof, dict) or any(
                proof.get(k) != ref.get(k) for k in ("receipt_id", "log_sha256", "status")
            ):
                raise DomainError(
                    "MEMORY_SOURCE_CHANGED", "Recorded sandbox receipt does not match"
                )
            fields[f"receipt:{i}"] = f"{ref['stage']}: {ref['status']} ({h})"
    return fields


def visible_snapshot(settings: Settings, task: Row, snapshot: Row) -> Row:
    if not snapshot:
        return snapshot
    rows = []
    if task.get("audit_run_id"):
        rid = UUID(str(task["audit_run_id"]))
        with connect(settings) as conn:
            run = run_scope(conn, rid)
            if run["project_id"] == settings.project_id and run["actor"] in settings.allowed_actors:
                for item in snapshot.get("advisories", []):
                    if readable_hit(conn, run, rid, item):
                        rows.append(item)
    # Reconstruct all presentation fields from the still-visible revisions.
    return {
        **snapshot,
        "advisories": rows,
        "excluded": [],
        "plan_hints": [
            f"[reference-only] {r['subject_key']} ({r['version_status']}, "
            f"confidence {r['confidence']:.2f}): {r['text'][:240]}"
            for r in rows
            if not r["requires_reverification"] and r["confidence"] >= 0.5
        ][:3],
        "confirmed_facts": [
            f"{r['subject_key']} @ {r['commit']}: {r['text'][:240]}"
            for r in rows
            if snapshot.get("follow_up") and r["version_status"] == "current" and r["evidence_ids"]
        ][:3],
    }
