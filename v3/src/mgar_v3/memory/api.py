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
from mgar_v3.memory.search_view import public_result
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
        with request.app.state.engine.transaction() as conn:
            candidates = conn.execute(
                "WITH latest AS ("
                "SELECT candidate_id,status,array_to_string(issues,',') reason,formal_id memory_id,"
                "kind,created_at,risk,revision,source_event_id FROM knowledge.review_candidates "
                "WHERE (project_id,repository,actor)=(%s,%s,%s) UNION ALL "
                "SELECT c.candidate_id,c.status,c.reason,p.memory_id,c.payload->>'proposed_kind',"
                "s.created_at,NULL,NULL,s.source_event_id FROM knowledge.memory_candidates c JOIN "
                "knowledge.memory_jobs j USING(job_id) JOIN knowledge.memory_source_events s "
                "USING(source_event_id) LEFT JOIN "
                "knowledge.memory_payloads_v2 p USING(candidate_id) "
                "WHERE (s.project_id,s.repository,s.actor)=(%s,%s,%s) "
                "ORDER BY created_at DESC,candidate_id LIMIT 50) "
                "SELECT c.*,m.status lifecycle,CASE WHEN m.status='active' AND EXISTS("
                "SELECT 1 FROM knowledge.memory_search_documents d JOIN "
                "knowledge.memory_index_generations g USING(generation_id) JOIN "
                "knowledge.memory_index_sources a ON a.memory_id=d.memory_id AND "
                "a.namespace=g.namespace AND a.version=d.version WHERE g.state='active' AND "
                "d.memory_id=c.memory_id) THEN 'indexed' ELSE 'pending' END index_state "
                "FROM latest c LEFT JOIN knowledge.memory_records m USING(memory_id) "
                "ORDER BY c.created_at DESC,c.candidate_id",
                (*jobs.scope(cfg), *jobs.scope(cfg)),
            ).fetchall()
        return {
            "workers": request.app.state.memory_consumer.health,
            "repository": cfg.repository,
            "index": IndexService(cfg, engine=request.app.state.engine).status(),
            "jobs": jobs.job_status(cfg),
            "recent_candidates": candidates,
        }

    @router.get("/search")
    def search(
        q: Annotated[str, Query(min_length=1, max_length=2000)],
        top_k: Annotated[int, Query(ge=1, le=32)] = 8,
        commit: Annotated[str | None, Query(pattern=r"^[0-9a-f]{40}$")] = None,
        wait_through_revision: Annotated[int | None, Query(ge=0)] = None,
        timeout_seconds: Annotated[float, Query(ge=0, le=30)] = 5,
        cfg: Settings = scope_dependency,
    ) -> dict[str, Any]:
        result = IndexService(cfg).search_engineering(
            q, top_k, commit=commit, current_only=commit is not None,
            wait_through_revision=wait_through_revision, timeout_seconds=timeout_seconds
        )
        return public_result(result, commit)

    @router.get("/records/{memory_id}")
    def record(
        memory_id: UUID, request: Request, cfg: Settings = scope_dependency
    ) -> dict[str, Any]:
        item = MemoryStore(cfg).get(memory_id, include_inactive=True)
        with request.app.state.engine.transaction() as conn:
            sources = conn.execute(
                "SELECT s.source_type,s.source_hash,s.source_event_id,b.candidate_id "
                "FROM (SELECT x.candidate_id,x.source_event_id FROM "
                "knowledge.memory_candidate_sources x WHERE x.memory_id=%s UNION ALL "
                "SELECT p.candidate_id,p.source_event_id FROM knowledge.memory_payloads_v2 p "
                "WHERE p.memory_id=%s) b JOIN "
                "knowledge.memory_source_events s USING(source_event_id) "
                "WHERE (s.project_id,s.repository,s.actor)=(%s,%s,%s) "
                "ORDER BY s.created_at,s.source_event_id LIMIT 100",
                (memory_id, memory_id, *jobs.scope(cfg)),
            ).fetchall()
            events = conn.execute(
                "SELECT stage,recorded_at,request_hash,action_id,harness_action_id,outcome FROM "
                "knowledge.memory_usage_events WHERE memory_id=%s ORDER BY usage_id DESC LIMIT 100",
                (memory_id,),
            ).fetchall()
        return {
            "record": item.model_dump(mode="json"),
            "source": sources[0] if sources else None,
            "sources": sources,
            "usage": events,
        }

    @router.get("/records/{memory_id}/lineage")
    def lineage(memory_id: UUID, cfg: Settings = scope_dependency) -> dict[str, Any]:
        return usage.lineage(cfg, memory_id)

    @router.post("/records/{memory_id}/revoke")
    def revoke(memory_id: UUID, body: RevokeInput, cfg: Settings = scope_dependency) -> Any:
        return MemoryStore(cfg).revoke(memory_id, body.reason)

    @router.post("/sources/{source_id}/revoke")
    def revoke_source(
        source_id: UUID, body: RevokeInput, request: Request, cfg: Settings = scope_dependency
    ) -> Any:
        from mgar_v3.memory.intelligence import assert_owner, sensitive
        from mgar_v3.web_access import SESSION_COOKIE

        if sensitive(body.reason):
            raise DomainError("MEMORY_REASON_REJECTED", "Unsafe audit reason", 422)
        with request.app.state.engine.transaction() as conn:
            if not conn.execute(
                "SELECT 1 FROM knowledge.memory_source_events WHERE source_event_id=%s "
                "AND (project_id,repository,actor)=(%s,%s,%s) FOR UPDATE",
                (source_id, *jobs.scope(cfg)),
            ).fetchone():
                raise DomainError("MEMORY_SOURCE_NOT_FOUND", "Unknown source in this scope", 404)
            if cfg.memory_intelligence_enabled or conn.execute(
                "SELECT 1 WHERE EXISTS(SELECT 1 FROM knowledge.review_candidates "
                "WHERE source_event_id=%(source)s) OR EXISTS(SELECT 1 FROM "
                "knowledge.memory_candidate_sources WHERE source_event_id=%(source)s) OR EXISTS("
                "SELECT 1 FROM knowledge.memory_recipe_verdicts WHERE source_event_id=%(source)s) "
                "OR EXISTS(SELECT 1 FROM knowledge.memory_observation_recovery "
                "WHERE source_event_id=%(source)s)",
                {"source": source_id},
            ).fetchone():
                if request.headers.get("origin") not in cfg.web_allowed_origins:
                    raise DomainError("ORIGIN_DENIED", "Owner origin required", 403)
                assert_owner(
                    conn,
                    request.cookies.get(SESSION_COOKIE, ""),
                    request.headers.get("X-CSRF-Token", ""),
                )
            conn.execute(
                "INSERT INTO knowledge.memory_source_revocations(source_event_id,reason) "
                "VALUES(%s,%s) ON CONFLICT DO NOTHING",
                (source_id, body.reason),
            )
        return {"source_event_id": source_id, "revoked": True}

    @router.post("/generations", status_code=202)
    def build(request: Request, cfg: Settings = scope_dependency) -> dict[str, Any]:
        return {"generation_id": IndexService(cfg, engine=request.app.state.engine).create()}

    def scoped_generation(cfg: Settings, generation: UUID, request: Request) -> IndexService:
        index = IndexService(cfg, engine=request.app.state.engine)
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
    def verify(
        generation: UUID, request: Request, cfg: Settings = scope_dependency
    ) -> dict[str, Any]:
        return scoped_generation(cfg, generation, request).verify(generation)

    @router.post("/generations/{generation}/activate")
    def activate(
        generation: UUID, body: Activation, request: Request, cfg: Settings = scope_dependency
    ) -> Any:
        scoped_generation(cfg, generation, request).activate(generation, body.expected_active)
        return {"active": generation}

    @router.post("/generations/{generation}/cleanup")
    def cleanup(
        generation: UUID, request: Request, cfg: Settings = scope_dependency
    ) -> dict[str, Any]:
        scoped_generation(cfg, generation, request).cleanup(generation)
        return {"retired": generation}

    app.include_router(router)
    from mgar_v3.memory.search_api import register as register_index_routes

    register_index_routes(app, settings, authenticated)
