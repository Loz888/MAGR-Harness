"""Read capabilities and compensate completed observations using the serving Engine."""

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from pydantic import Field

from mgar_v3.domain import Model
from mgar_v3.memory.maintenance import capabilities, recover_batch
from mgar_v3.settings import Settings


class RecoveryInput(Model):
    limit: int = Field(default=50, strict=True, ge=1, le=200)


def register(app: FastAPI, settings: Settings, authenticated: Callable[[Request], None]) -> None:
    router = APIRouter(prefix="/api/v3/memory-intelligence", dependencies=[Depends(authenticated)])

    def scope(
        repository: Annotated[
            str | None, Query(pattern=r"^[\w.-]+/[\w.-]+$", max_length=200)
        ] = None,
    ) -> Settings:
        return (
            settings.model_copy(update={"repository": repository.lower()})
            if repository
            else settings
        )

    scoped = Depends(scope)

    @router.get("/capabilities")
    def status(request: Request, cfg: Settings = scoped) -> dict[str, Any]:
        return capabilities(request.app.state.engine, cfg)

    @router.post("/recover")
    def recover(
        request: Request, body: RecoveryInput, cfg: Settings = scoped
    ) -> dict[str, Any]:
        return recover_batch(request.app.state.engine, cfg, body.limit)

    app.include_router(router)
