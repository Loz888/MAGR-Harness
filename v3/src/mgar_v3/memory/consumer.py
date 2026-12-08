"""Service-owned polling for the job ledger and rebuildable search index."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

import psycopg

from mgar_v3.coordination.engine import Engine
from mgar_v3.domain import DomainError
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.maintenance import recover_one
from mgar_v3.settings import Settings


class MemoryConsumer:
    def __init__(self, settings: Settings, engine: Engine):
        self.engine = engine
        self.index = IndexService(settings, engine=engine)
        self.settings = settings
        self.health: dict[str, dict[str, str | int | None]] = {
            lane: {
                "state": "starting" if settings.memory_intelligence_enabled else "disabled",
                "reason": None,
                "last_tick": None,
                "work_items": 0,
            }
            for lane in ("jobs", "index")
        }

    async def _poll(self, lane: str, tick: Callable[[], bool], stopped: asyncio.Event) -> None:
        backoff = 0.5
        count = 0
        state = self.health[lane]
        while not stopped.is_set():
            try:
                worked = await asyncio.to_thread(tick)
                count += int(worked)
                state.update(state="ready", reason=None, work_items=count)
                backoff = 0.5
                delay = 0 if worked else self.settings.memory_maintenance_interval
            except (DomainError, psycopg.Error, OSError, ValueError) as exc:
                reason = exc.code if isinstance(exc, DomainError) else type(exc).__name__
                state.update(state="degraded", reason=reason)
                delay = backoff
                backoff = min(backoff * 2, 30)
            state["last_tick"] = datetime.now(UTC).isoformat()
            if delay:
                try:
                    await asyncio.wait_for(stopped.wait(), timeout=delay)
                except TimeoutError:
                    pass
        state["state"] = "stopped"

    def _recover(self) -> bool:
        item = recover_one(self.engine, self.settings, all_repositories=True)
        if item and item["status"] != "complete":
            raise DomainError(
                item["reason"] or "MEMORY_RECOVERY_FAILED", "Source recovery incomplete"
            )
        return item is not None

    async def run(self, stopped: asyncio.Event) -> None:
        if not self.settings.memory_intelligence_enabled:
            return
        async with asyncio.TaskGroup() as group:
            group.create_task(self._poll("jobs", self._recover, stopped))
            group.create_task(self._poll("index", self.index.run_once, stopped))
