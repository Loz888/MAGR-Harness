"""Separate proposal and human review boundaries for project memory."""

from collections.abc import Callable
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import FileResponse

from mgar_v3.domain import DomainError
from mgar_v3.memory import extraction, jobs
from mgar_v3.memory.intelligence import MemoryIntelligence
from mgar_v3.memory.intelligence_models import (
    CandidateInput,
    ExtractInput,
    LifecycleInput,
    ReviewBinding,
    ReviewInput,
)
from mgar_v3.settings import ROOT, Settings
from mgar_v3.web_access import SESSION_COOKIE, BrowserSession


def register(
    app: FastAPI,
    settings: Settings,
    authenticated: Callable[[Request], None],
    browser_user: Callable[[Request], BrowserSession],
) -> None:
    router = APIRouter(prefix="/api/v3/memory-intelligence", dependencies=[Depends(authenticated)])

    def service(
        request: Request,
        repository: Annotated[
            str | None, Query(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=200)
        ] = None,
    ) -> MemoryIntelligence:
        cfg = (
            settings.model_copy(update={"repository": repository.lower()})
            if repository
            else settings
        )
        return MemoryIntelligence(request.app.state.engine, cfg)

    dep = Depends(service)
    owner = Depends(browser_user)

    @router.post("/candidates")
    async def propose(request: Request, svc: MemoryIntelligence = dep) -> dict[str, Any]:
        # Read bounded wire bytes to detect duplicate JSON keys.
        wire = bytearray()
        async for chunk in request.stream():
            if len(wire) + len(chunk) > 32768:
                raise DomainError("MEMORY_INPUT_LIMIT", "Candidate exceeds 32 KiB", 413)
            wire.extend(chunk)
        try:
            item = CandidateInput.model_validate(extraction.strict_json(wire.decode()))
        except (ValueError, RecursionError) as exc:
            raise DomainError("MEMORY_INVALID_CANDIDATE", "Invalid candidate schema", 422) from exc
        return svc.propose(item.source_event_id, item.proposal, item.idempotency_key)

    @router.get("/candidates")
    def listing(
        limit: Annotated[int, Query(ge=1, le=100)] = 40,
        offset: Annotated[int, Query(ge=0)] = 0,
        svc: MemoryIntelligence = dep,
    ) -> dict[str, Any]:
        return {"candidates": svc.listing(limit, offset)}

    @router.get("/candidates/{candidate_id}")
    def detail(
        candidate_id: UUID, include_merge_suggestions: bool = False, svc: MemoryIntelligence = dep
    ) -> dict[str, Any]:
        row = svc.get(candidate_id)
        if include_merge_suggestions:
            from mgar_v3.memory.merge_suggestions import suggestions

            row["merge_suggestions"] = suggestions(svc, row)
        return row

    @router.post("/candidates/{candidate_id}/review", dependencies=[owner])
    def review(
        candidate_id: UUID, body: ReviewInput, request: Request, svc: MemoryIntelligence = dep
    ) -> dict[str, Any]:
        return svc.review(
            candidate_id,
            body,
            cookie=request.cookies.get(SESSION_COOKIE, ""),
            csrf=request.headers.get("X-CSRF-Token", ""),
        )

    @router.post("/candidates/{candidate_id}/reconsider", dependencies=[owner])
    def reconsider(
        candidate_id: UUID, body: ReviewBinding, request: Request, svc: MemoryIntelligence = dep
    ) -> dict[str, Any]:
        return svc.reconsider(
            candidate_id,
            body,
            cookie=request.cookies.get(SESSION_COOKIE, ""),
            csrf=request.headers.get("X-CSRF-Token", ""),
        )

    @router.post("/runs/{run_id}/extract")
    def extract(run_id: UUID, body: ExtractInput, svc: MemoryIntelligence = dep) -> dict[str, Any]:
        with svc.engine.transaction() as conn:
            sources = conn.execute(
                "SELECT source_event_id FROM knowledge.memory_source_events WHERE "
                "run_id=%s AND (project_id,repository,actor)=(%s,%s,%s) AND "
                "(%s::uuid IS NULL OR source_event_id=%s) ORDER BY "
                "created_at,source_event_id LIMIT 2",
                (run_id, *jobs.scope(svc.settings), body.source_event_id, body.source_event_id),
            ).fetchall()
        if not sources:
            raise DomainError("MEMORY_SOURCE_NOT_FOUND", "Completed source not found in scope", 404)
        if len(sources) > 1:
            raise DomainError("MEMORY_SOURCE_AMBIGUOUS", "Select the exact source event")
        results = svc.extract(
            sources[0]["source_event_id"],
            send=extraction.dispatch if body.path == "model" else None,
        )
        return {"candidates": results}

    @router.post("/memories/{memory_id}/lifecycle", dependencies=[owner])
    def lifecycle(
        memory_id: UUID, body: LifecycleInput, request: Request, svc: MemoryIntelligence = dep
    ) -> dict[str, Any]:
        return svc.lifecycle(
            memory_id,
            body,
            cookie=request.cookies.get(SESSION_COOKIE, ""),
            csrf=request.headers.get("X-CSRF-Token", ""),
        )

    app.include_router(router)

    @app.get("/memory-intelligence/review", dependencies=[owner], include_in_schema=False)
    def review_page() -> FileResponse:
        return FileResponse(ROOT / "web" / "memory_review.html")
