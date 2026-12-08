"""Serialize version and provenance guidance for operator search clients."""

from typing import Any

from mgar_v3.memory.model import MemoryRecord
from mgar_v3.memory.retrieval import version_status


def public_result(result: dict[str, Any], commit: str | None) -> dict[str, Any]:
    for hit in result["hits"]:
        state = version_status(MemoryRecord.model_validate(hit["record"]), commit)
        hit["version_status"] = state
        hit["requires_reverification"] = state in {"historical", "stale"} or (
            hit["source_mode"] == "unknown"
        )
    return result
