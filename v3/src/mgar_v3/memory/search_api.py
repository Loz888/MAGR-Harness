"""Bounded operator search and maintenance over authenticated host scope."""

from collections.abc import Callable
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request
from pydantic import Field

from mgar_v3.domain import Model
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.search_view import public_result
from mgar_v3.settings import Settings


class SearchInput(Model):
    query: str = Field(min_length=1, max_length=16384)
    top_k: int | None = Field(default=None, ge=1, le=32)
    candidate_k: int | None = Field(default=None, ge=1, le=512)
    mode: Literal["bm25", "dense", "hybrid", "hybrid_rerank"] | None = None
    execution_mode: Literal["fixture", "live", "host"] = "fixture"
    include_unknown: bool = False
    kinds: list[Literal["episodic", "semantic", "procedural"]] | None = None
    commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")


class SyncInput(Model):
    generation: UUID | None = None
    batch_size: int = Field(default=50, ge=1, le=128)
    rebuild: bool = False


def register(app: FastAPI, settings: Settings, authenticated: Callable[[Request], None]) -> None:
    router = APIRouter(prefix="/api/v3/memory-intelligence", dependencies=[Depends(authenticated)])

    @router.post("/search")
    def search(body: SearchInput) -> dict[str, Any]:
        result = IndexService(settings).search_engineering(**body.model_dump())
        return public_result(result, body.commit)

    @router.post("/index/sync")
    def sync(body: SyncInput, request: Request) -> dict[str, Any]:
        return IndexService(settings, engine=request.app.state.engine).sync(
            body.batch_size, rebuild=body.rebuild, generation=body.generation
        )

    app.include_router(router)
