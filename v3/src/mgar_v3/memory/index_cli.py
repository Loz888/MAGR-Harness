"""Local-operator commands for generation build, verification, and cutover."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from mgar_v3.coordination.engine import Engine
from mgar_v3.domain import DomainError, digest
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory.hybrid import CONFIG, IndexService
from mgar_v3.memory.search_view import public_result
from mgar_v3.settings import Settings


def register(commands: argparse._SubParsersAction[Any]) -> None:
    for name in (
        "inventory",
        "backfill",
        "index-build",
        "index-sync",
        "index-verify",
        "index-activate",
        "index-status",
        "index-wait",
        "search",
        "cleanup-index",
    ):
        sub = commands.add_parser(name)
        sub.add_argument("--output", type=Path)
        if name == "index-sync":
            sub.add_argument("--generation", type=UUID)
            sub.add_argument("--batch-size", type=int, default=50)
            sub.add_argument("--rebuild", action="store_true")
        if name == "inventory":
            sub.add_argument("--scope", choices=["all-authorized"], default="all-authorized")
        if name in ("index-build", "backfill"):
            sub.add_argument("--manifest", required=True, type=Path)
        if name in ("index-verify", "index-activate", "cleanup-index", "search"):
            sub.add_argument("--generation", required=name != "search", type=UUID)
        if name == "backfill":
            group = sub.add_mutually_exclusive_group(required=True)
            group.add_argument("--dry-run", action="store_true")
            group.add_argument("--execute", action="store_true")
        if name == "index-activate":
            sub.add_argument("--expected-active", required=True)
        if name == "index-wait":
            sub.add_argument("--through-revision", required=True, type=int)
            sub.add_argument("--timeout-seconds", default=30, type=float)
        if name == "search":
            sub.add_argument("--query", required=True)
            sub.add_argument("--commit", help="Retrieve records for this Git commit")
            sub.add_argument("--wait-through-revision", type=int)
            sub.add_argument("--timeout-seconds", type=float, default=5)
            sub.add_argument("--top-k", default=8, type=int)
            sub.add_argument("--mode", choices=["hybrid", "bm25", "dense", "hybrid_rerank"])
            sub.add_argument(
                "--execution-mode", choices=("fixture", "live", "host"), default="fixture"
            )
            sub.add_argument("--include-unknown", action="store_true")
            sub.add_argument("--candidate-k", type=int)
            sub.add_argument("--evaluation-only", action="store_true")
            sub.add_argument("--trace", action="store_true")


def inventory(index: IndexService) -> dict[str, Any]:
    settings = index.settings
    with index.connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        scopes = conn.execute(
            "SELECT n.namespace,n.revision,count(s.memory_id) eligible FROM "
            "knowledge.memory_namespace_revisions n LEFT JOIN knowledge.memory_index_sources s "
            "USING(namespace) WHERE n.namespace->>1=%s AND (n.namespace->>0='personal' OR "
            "n.namespace->>-1=ANY(%s)) GROUP BY n.namespace,n.revision ORDER BY n.namespace",
            (settings.project_id, settings.allowed_actors),
        ).fetchall()
        reasons = conn.execute(
            "SELECT memory_kind,status,verification_status,count(*) n FROM "
            "knowledge.memory_records "
            "WHERE project_id=%s AND actor=ANY(%s) AND NOT EXISTS (SELECT 1 FROM "
            "knowledge.memory_index_sources s WHERE s.memory_id=memory_records.memory_id AND "
            "s.namespace=jsonb_build_array('engineering',project_id,repository,actor)) GROUP BY "
            "memory_kind,status,verification_status ORDER BY 1,2,3",
            (settings.project_id, settings.allowed_actors),
        ).fetchall()
        cas_refs = conn.execute(
            "SELECT DISTINCT unnest(ARRAY[coalesce(m.summary_hash,l.summary_hash),p.recipe_hash]) "
            "AS hash FROM knowledge.memory_index_sources s LEFT JOIN knowledge.memory_records m "
            "USING(memory_id) LEFT JOIN knowledge.memories l USING(memory_id) "
            "LEFT JOIN knowledge.memory_procedural p USING(memory_id) WHERE "
            "s.namespace->>0='engineering' AND s.namespace->>1=%s AND s.namespace->>-1=ANY(%s)",
            (settings.project_id, settings.allowed_actors),
        ).fetchall()
        excluded_personal = conn.execute(
            "SELECT CASE WHEN v.status<>'active' THEN v.status WHEN v.valid_until<=now() THEN "
            "'expired' ELSE 'no_project_access' END reason,count(*) n FROM "
            "app.personal_memory_items i JOIN app.personal_memory_versions v ON "
            "v.memory_id=i.memory_id AND v.version=i.current_version WHERE i.tenant_id=%s AND "
            "NOT EXISTS (SELECT 1 FROM knowledge.memory_index_sources s WHERE s.namespace="
            "jsonb_build_array('personal',i.tenant_id,i.user_id) AND s.memory_id=i.memory_id) "
            "GROUP BY 1 ORDER BY 1",
            (settings.project_id,),
        ).fetchall()
        kb = conn.execute(
            "SELECT vector_dims(sc.embedding) dimension,count(*) n FROM "
            "knowledge.snapshot_chunks sc "
            "JOIN knowledge.snapshots snap USING(snapshot_id) WHERE snap.project_id=%s "
            "AND snap.actor=ANY(%s) GROUP BY 1 ORDER BY 1",
            (settings.project_id, settings.allowed_actors),
        ).fetchall()
    cas_summary: dict[str, int] = {}
    for ref in cas_refs:
        if not ref["hash"]:
            continue
        try:
            index.cas.read(ref["hash"])
            reason = "valid"
        except (DomainError, OSError) as exc:
            reason = exc.code if isinstance(exc, DomainError) else "ARTIFACT_IO_ERROR"
        cas_summary[reason] = cas_summary.get(reason, 0) + 1
    result = {
        "project": settings.project_id,
        "namespaces": scopes,
        "excluded_engineering": reasons,
        "excluded_personal": excluded_personal,
        "eligible_source_cas": cas_summary,
        "knowledge_vectors": kb,
        "config": CONFIG,
    }
    return {**result, "inventory_hash": digest(result)}


def run(args: argparse.Namespace, settings: Settings) -> dict[str, Any]:
    write = args.operation in {
        "index-sync",
        "index-build",
        "index-verify",
        "index-activate",
        "cleanup-index",
    } or (args.operation == "backfill" and not args.dry_run)
    if not write:
        return _run(args, IndexService(settings))
    engine = Engine(settings, ArtifactStore(settings.artifact_root))
    try:
        return _run(args, IndexService(settings, engine=engine))
    finally:
        engine.close()


def _run(args: argparse.Namespace, index: IndexService) -> dict[str, Any]:
    settings = index.settings
    name = args.operation
    if name == "index-sync":
        return index.sync(args.batch_size, rebuild=args.rebuild, generation=args.generation)
    if name == "inventory":
        return inventory(index)
    if name in ("index-build", "backfill"):
        manifest = json.loads(args.manifest.read_text())
        expected = manifest.pop("inventory_hash")
        current_inventory = inventory(index)
        authorized = {tuple(i["namespace"]) for i in current_inventory["namespaces"]}
        selected = {tuple(i["namespace"]) for i in manifest["namespaces"]}
        if not selected.issubset(authorized):
            raise DomainError(
                "MEMORY_SCOPE_DENIED", "Manifest contains an unauthorized scope.", 403
            )
        if expected != digest(manifest) or manifest["project"] != settings.project_id:
            raise DomainError("MEMORY_INVENTORY_INVALID", "Inventory or project changed.", 409)
        if name == "backfill" and args.dry_run:
            if any(key != "valid" for key in current_inventory["eligible_source_cas"]):
                raise DomainError(
                    "MEMORY_SOURCE_CAS_UNREADABLE",
                    "Inspect eligible_source_cas in the current inventory.",
                    409,
                )
            return {
                "dry_run": True,
                "namespaces": manifest["namespaces"],
                "inventory_hash": expected,
            }
        built = []
        failures: list[dict[str, Any]] = []
        retry_before = datetime.now(UTC)
        for scope in manifest["namespaces"] or [{"namespace": index.namespace}]:
            ns = scope["namespace"]
            pointer = index.status(ns)
            gen = index.create(ns)
            while True:
                try:
                    if not index.step(gen, retry_before=retry_before):
                        break
                except (DomainError, ValueError, UnicodeError, OSError) as exc:
                    code = exc.code if isinstance(exc, DomainError) else type(exc).__name__
                    with index.connect() as c:
                        recorded = c.execute(
                            "SELECT 1 FROM knowledge.memory_index_retries WHERE "
                            "generation_id=%s AND reason=%s LIMIT 1",
                            (gen, code),
                        ).fetchone()
                    if not recorded:
                        raise
            with index.connect() as c:
                outstanding = c.execute(
                    "SELECT reason,count(*) pending FROM knowledge.memory_index_retries "
                    "WHERE generation_id=%s GROUP BY reason ORDER BY reason",
                    (gen,),
                ).fetchall()
            failures.extend({"generation_id": str(gen), **r} for r in outstanding)
            built.append(
                {
                    "namespace": ns,
                    "generation_id": str(gen),
                    "previous_generation": str(pointer["generation_id"])
                    if pointer["generation_id"]
                    else None,
                }
            )
        return {
            "status": "failed" if failures else "built",
            "failures": failures,
            "generations": built,
            "generation_id": built[0]["generation_id"] if len(built) == 1 else None,
        }
    if name == "index-verify":
        return index.verify(args.generation)
    if name == "index-activate":
        previous = None if args.expected_active.lower() == "none" else UUID(args.expected_active)
        index.activate(args.generation, previous)
        return {"active": str(args.generation)}
    if name == "cleanup-index":
        index.cleanup(args.generation)
        return {"retired": str(args.generation)}
    if name == "index-status":
        return index.status()
    if name == "index-wait":
        return index.wait(args.through_revision, args.timeout_seconds)
    if bool(args.generation) != args.evaluation_only:
        raise DomainError(
            "MEMORY_EVALUATION_SCOPE", "An evaluation query requires a generation.", 422
        )
    result = index.search_engineering(
        args.query,
        args.top_k,
        commit=getattr(args, "commit", None),
        evaluation_generation=args.generation,
        mode=args.mode,
        execution_mode=args.execution_mode,
        include_unknown=args.include_unknown,
        candidate_k=args.candidate_k,
        wait_through_revision=args.wait_through_revision,
        timeout_seconds=args.timeout_seconds,
    )
    return public_result(result, getattr(args, "commit", None))
