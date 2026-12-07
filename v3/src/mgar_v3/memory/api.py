"""Operator views of the configured engineering scope and maintenance controls."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from psycopg.types.json import Jsonb
from pydantic import Field

from mgar_v3.domain import DomainError, Model
from mgar_v3.memory import jobs, usage
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.store import MemoryStore
from mgar_v3.settings import Settings


class RevokeInput(Model):
    reason: str = Field(min_length=1, max_length=500)


class Activation(Model):
    expected_active: UUID | None


def register(app: FastAPI, settings: Settings, authenticated: Callable[[Request], None]) -> None:
    router = APIRouter(prefix="/api/v3/memory", dependencies=[Depends(authenticated)])

    def scoped(
        repository: Annotated[
            str | None, Query(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=200)
        ] = None,
    ) -> Settings:
        return (
            settings.model_copy(update={"repository": repository.lower()})
            if repository
            else settings
        )

    scope_dependency = Depends(scoped)

    @router.get("/model-readiness")
    def readiness(cfg: Settings = scope_dependency) -> dict[str, Any]:
        from mgar_v3.rag.bge import BGEClient

        return BGEClient(cfg).doctor()

    @router.get("/status")
    def status(request: Request, cfg: Settings = scope_dependency) -> dict[str, Any]:
        with jobs.connect(cfg) as conn:
            candidates = conn.execute(
                "SELECT c.candidate_id,c.status,c.reason,p.memory_id,m.status lifecycle,"
                "c.payload->>'proposed_kind' kind, CASE WHEN m.status='active' AND EXISTS("
                "SELECT 1 FROM knowledge.memory_search_documents d JOIN "
                "knowledge.memory_index_generations g USING(generation_id) JOIN "
                "knowledge.memory_index_sources a ON a.memory_id=d.memory_id AND "
                "a.namespace=g.namespace AND a.version=d.version WHERE g.state='active' AND "
                "d.memory_id=m.memory_id) THEN 'indexed' ELSE 'pending' END index_state "
                "FROM knowledge.memory_candidates c JOIN knowledge.memory_jobs j USING(job_id) "
                "JOIN knowledge.memory_source_events s USING(source_event_id) LEFT JOIN "
                "knowledge.memory_payloads_v2 p USING(candidate_id) LEFT JOIN "
                "knowledge.memory_records m ON m.memory_id=p.memory_id WHERE "
                "(s.project_id,s.repository,s.actor)=(%s,%s,%s) "
                "ORDER BY s.created_at DESC,c.ordinal,c.candidate_id LIMIT 50",
                jobs.scope(cfg),
            ).fetchall()
        return {
            "workers": request.app.state.memory_consumer.health,
            "repository": cfg.repository,
            "index": IndexService(cfg).status(),
            "jobs": jobs.job_status(cfg),
            "recent_candidates": candidates,
        }

    @router.get("/search")
    def search(
        q: Annotated[str, Query(min_length=1, max_length=2000)],
        top_k: Annotated[int, Query(ge=1, le=32)] = 8,
        wait_through_revision: Annotated[int | None, Query(ge=0)] = None,
        timeout_seconds: Annotated[float, Query(ge=0, le=30)] = 5,
        cfg: Settings = scope_dependency,
    ) -> dict[str, Any]:
        return IndexService(cfg).search_engineering(
            q, top_k, wait_through_revision=wait_through_revision, timeout_seconds=timeout_seconds
        )

    @router.get("/records/{memory_id}")
    def record(memory_id: UUID, cfg: Settings = scope_dependency) -> dict[str, Any]:
        item = MemoryStore(cfg).get(memory_id, include_inactive=True)
        with jobs.connect(cfg) as conn:
            source = conn.execute(
                "SELECT s.source_type,s.source_hash,s.source_event_id FROM "
                "knowledge.memory_payloads_v2 p JOIN knowledge.memory_source_events s "
                "USING(source_event_id) WHERE memory_id=%s AND "
                "(s.project_id,s.repository,s.actor)=(%s,%s,%s)",
                (memory_id, *jobs.scope(cfg)),
            ).fetchone()
            events = conn.execute(
                "SELECT stage,recorded_at,request_hash,action_id,harness_action_id,outcome FROM "
                "knowledge.memory_usage_events WHERE memory_id=%s ORDER BY usage_id DESC LIMIT 100",
                (memory_id,),
            ).fetchall()
        return {"record": item.model_dump(mode="json"), "source": source, "usage": events}

    @router.get("/records/{memory_id}/lineage")
    def lineage(memory_id: UUID, cfg: Settings = scope_dependency) -> dict[str, Any]:
        return usage.lineage(cfg, memory_id)

    @router.post("/records/{memory_id}/revoke")
    def revoke(memory_id: UUID, body: RevokeInput, cfg: Settings = scope_dependency) -> Any:
        return MemoryStore(cfg).revoke(memory_id, body.reason)

    @router.post("/sources/{source_id}/revoke")
    def revoke_source(source_id: UUID, body: RevokeInput, cfg: Settings = scope_dependency) -> Any:
        with jobs.connect(cfg) as conn:
            if not conn.execute(
                "SELECT 1 FROM knowledge.memory_source_events WHERE source_event_id=%s "
                "AND (project_id,repository,actor)=(%s,%s,%s) FOR UPDATE",
                (source_id, *jobs.scope(cfg)),
            ).fetchone():
                raise DomainError("MEMORY_SOURCE_NOT_FOUND", "Unknown source in this scope", 404)
            conn.execute(
                "INSERT INTO knowledge.memory_source_revocations(source_event_id,reason) "
                "VALUES(%s,%s) ON CONFLICT DO NOTHING",
                (source_id, body.reason),
            )
        return {"source_event_id": source_id, "revoked": True}

    @router.post("/generations", status_code=202)
    def build(cfg: Settings = scope_dependency) -> dict[str, Any]:
        return {"generation_id": IndexService(cfg).create()}

    def scoped_generation(cfg: Settings, generation: UUID) -> IndexService:
        index = IndexService(cfg)
        with index.connect() as conn:
            present = conn.execute(
                "SELECT 1 FROM knowledge.memory_index_generations "
                "WHERE generation_id=%s AND namespace=%s",
                (generation, Jsonb(index.namespace)),
            ).fetchone()
        if not present:
            raise DomainError("MEMORY_GENERATION_UNKNOWN", "Unknown generation in this scope", 404)
        return index

    @router.post("/generations/{generation}/verify")
    def verify(generation: UUID, cfg: Settings = scope_dependency) -> dict[str, Any]:
        return scoped_generation(cfg, generation).verify(generation)

    @router.post("/generations/{generation}/activate")
    def activate(generation: UUID, body: Activation, cfg: Settings = scope_dependency) -> Any:
        scoped_generation(cfg, generation).activate(generation, body.expected_active)
        return {"active": generation}

    @router.post("/generations/{generation}/cleanup")
    def cleanup(generation: UUID, cfg: Settings = scope_dependency) -> dict[str, Any]:
        scoped_generation(cfg, generation).cleanup(generation)
        return {"retired": generation}

    app.include_router(router)
