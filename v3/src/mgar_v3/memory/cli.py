"""Operator commands using the configured instance identity and database."""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg

from mgar_v3.domain import DomainError
from mgar_v3.memory import index_cli
from mgar_v3.settings import Settings


def register(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="operation", required=True)
    index_cli.register(commands)
    for name in ("status", "candidates", "extract", "recover"):
        sub = commands.add_parser(name)
        sub.add_argument("--output", type=Path)
        if name == "extract":
            sub.add_argument("--source-event-id", required=True, type=UUID)
            sub.add_argument("--path", choices=["host", "model"], default="host")
        if name in {"recover", "candidates"}:
            sub.add_argument("--limit", type=int, default=50)
        if name == "candidates":
            sub.add_argument("--offset", type=int, default=0)
    for name in (
        "model-prepare",
        "model-doctor",
        "jobs",
        "worker",
        "promotions",
        "lineage",
        "legacy-inventory",
        "legacy-rebuild",
        "cleanup-legacy",
    ):
        sub = commands.add_parser(name)
        if name in {"jobs", "worker", "promotions"}:
            actions = sub.add_subparsers(dest="action", required=True)
            if name == "jobs":
                reconcile = actions.add_parser("reconcile")
                reconcile.add_argument("--job-id", type=UUID, required=True)
                reconcile.add_argument("--output", type=Path)
            sub = actions.add_parser("run")
            if name != "worker":
                sub.add_argument("--once", action="store_true", required=True)
                sub.add_argument("--limit", type=int, default=1)
        if name == "model-prepare":
            sub.add_argument("--model", required=True, choices=["BAAI/bge-m3"])
        if name == "lineage":
            sub.add_argument("--memory-id", type=UUID, required=True)
        if name == "legacy-rebuild":
            sub.add_argument("--snapshot-id", type=UUID, required=True)
        if name == "cleanup-legacy":
            sub.add_argument("--manifest", type=Path, required=True)
            group = sub.add_mutually_exclusive_group(required=True)
            group.add_argument("--dry-run", action="store_true")
            group.add_argument("--execute", action="store_true")
        sub.add_argument("--output", type=Path, required=name == "model-prepare")


async def _worker(settings: Settings, output: Path | None) -> None:
    from mgar_v3.coordination.engine import Engine
    from mgar_v3.evidence.artifacts import ArtifactStore
    from mgar_v3.memory.consumer import MemoryConsumer

    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    if not settings.memory_intelligence_enabled:
        raise DomainError("MEMORY_DISABLED", "Enable the memory worker for this scope", 409)
    engine = Engine(settings, ArtifactStore(settings.artifact_root))
    worker = MemoryConsumer(settings, engine)

    async def observe() -> None:
        while not stopped.is_set():
            record = json.dumps({"time": datetime.now(UTC).isoformat(), "workers": worker.health})
            if output:
                with output.open("a") as stream:
                    stream.write(record + "\n")
            else:
                print(record, flush=True)
            try:
                await asyncio.wait_for(stopped.wait(), timeout=5)
            except TimeoutError:
                pass

    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(worker.run(stopped))
            group.create_task(observe())
    finally:
        engine.close()


def _execute(args: argparse.Namespace, settings: Settings) -> dict[str, Any]:
    from mgar_v3.memory import jobs

    if args.operation in {"status", "candidates", "extract", "recover"}:
        from mgar_v3.coordination.engine import Engine
        from mgar_v3.evidence.artifacts import ArtifactStore
        from mgar_v3.memory import extraction, maintenance
        from mgar_v3.memory.intelligence import MemoryIntelligence

        engine = Engine(settings, ArtifactStore(settings.artifact_root))
        try:
            if args.operation == "status":
                return maintenance.capabilities(engine, settings)
            if args.operation == "recover":
                return maintenance.recover_batch(engine, settings, args.limit)
            service = MemoryIntelligence(engine, settings)
            if args.operation == "extract":
                sender = extraction.dispatch if args.path == "model" else None
                return {"candidates": service.extract(args.source_event_id, send=sender)}
            if not 1 <= args.limit <= 100 or args.offset < 0:
                raise DomainError("MEMORY_PAGE_INVALID", "Expected a bounded offset and limit", 422)
            return {"candidates": service.listing(args.limit, args.offset)}
        finally:
            engine.close()
    if args.operation == "model-prepare":
        from mgar_v3.rag.bge import prepare_model

        return prepare_model(settings.bge_model_path, args.output)
    if args.operation == "model-doctor":
        from mgar_v3.rag.bge import BGEClient

        return BGEClient(settings).doctor()
    if args.operation == "lineage":
        from mgar_v3.memory.usage import lineage

        return lineage(settings, args.memory_id)
    if args.operation in {"legacy-inventory", "legacy-rebuild", "cleanup-legacy"}:
        from mgar_v3.coordination.engine import Engine
        from mgar_v3.evidence.artifacts import ArtifactStore
        from mgar_v3.knowledge import legacy

        engine = Engine(settings, ArtifactStore(settings.artifact_root))
        try:
            if args.operation == "legacy-inventory":
                return legacy.inventory_legacy(engine)
            if args.operation == "legacy-rebuild":
                return {"replacement_id": legacy.rebuild_legacy(engine, args.snapshot_id)}
            manifest = json.loads(args.manifest.read_bytes())
            return legacy.cleanup_legacy(engine, manifest, execute=args.execute)
        finally:
            engine.close()
    if args.operation == "worker":
        asyncio.run(_worker(settings, args.output))
        return {"status": "stopped"}
    if args.operation in {"jobs", "promotions"}:
        if args.action == "reconcile":
            with jobs.connect(settings) as conn:
                row = conn.execute(
                    "SELECT j.job_id,j.status,j.reason,c.state,c.provider_request_id,"
                    "c.response_hash,"
                    "c.reserved_micros,c.actual_micros FROM knowledge.memory_jobs j JOIN "
                    "knowledge.memory_source_events s USING(source_event_id) LEFT JOIN "
                    "knowledge.memory_model_calls c USING(job_id) WHERE j.job_id=%s AND "
                    "(s.project_id,s.repository,s.actor)=(%s,%s,%s)",
                    (args.job_id, *jobs.scope(settings)),
                ).fetchone()
            if row is None:
                raise DomainError("MEMORY_JOB_NOT_FOUND", "No job in this scope", 404)
            return {
                "job": row,
                "external_reconciliation_required": row["state"] in {"unknown", "dispatched"},
            }
        if not 1 <= args.limit <= 100:
            raise DomainError("MEMORY_LIMIT_INVALID", "Use a limit between 1 and 100", 422)
        kind = "promote" if args.operation == "promotions" else "extract"
        if kind == "promote":
            return {"status": "receipt_driven", "processed": 0}
        from mgar_v3.coordination.engine import Engine
        from mgar_v3.evidence.artifacts import ArtifactStore
        from mgar_v3.memory.maintenance import recover_batch

        engine = Engine(settings, ArtifactStore(settings.artifact_root))
        try:
            return recover_batch(engine, settings, args.limit)
        finally:
            engine.close()
    return index_cli.run(args, settings)


def run(args: argparse.Namespace) -> int:
    try:
        result = _execute(args, Settings())
        code = int(result.get("status") == "failed")
    except (DomainError, OSError, ValueError, KeyError, psycopg.Error) as exc:
        result = {"status": "failed", "reason": getattr(exc, "code", type(exc).__name__)}
        code = 1
    report = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    if args.output and args.operation != "worker":
        args.output.write_text(report + "\n")
    print(report)
    return code
