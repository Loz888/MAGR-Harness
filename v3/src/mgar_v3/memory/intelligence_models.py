"""Bounded inputs to the governed write API. The HTTP client supplies no trusted provenance."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from mgar_v3.domain import Model
from mgar_v3.memory.extraction import Proposal

Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class CandidateInput(Model):
    source_event_id: UUID
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[\w./:#-]+$")
    proposal: Proposal


class ReviewScope(Model):
    project_id: str
    repository: str
    actor: str
    execution_mode: Literal["fixture", "live", "host"]
    commit_sha: str | None


class ReviewBinding(Model):
    candidate_digest: Hash
    revision: int = Field(strict=True, ge=1)
    source_fingerprint: Hash
    predecessor_id: UUID | None
    scope: ReviewScope


class ReviewInput(ReviewBinding):
    decision: Literal["approve", "reject"]
    reason: str = Field(min_length=1, max_length=500)


class LifecycleInput(Model):
    operation: Literal["stale", "revoke"]
    expected_status: Literal["active", "stale"]
    reason: str = Field(min_length=1, max_length=500)


class ExtractInput(Model):
    source_event_id: UUID | None = None
    path: Literal["host", "model"] = "host"
