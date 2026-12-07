"""Scoped online retrieval over complete, versioned PostgreSQL indexes."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from pydantic import Field

from mgar_v3.domain import DomainError, Model
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.model import (
    MemoryKind,
    MemoryLifecycle,
    MemoryRecord,
    MemoryScope,
    MemoryVerification,
)
from mgar_v3.memory.store import MemoryStore
from mgar_v3.rag.embedding import Embedder
from mgar_v3.settings import Settings

MemoryVersionStatus = Literal["current", "historical", "repository", "project", "stale"]
RetrievalMode = Literal[
    "lexical_fallback",
    "lexical_reranked",
    "hybrid",
    "hybrid_reranked",
    "structured",
]

_TOP_K_MAX = 32
_RECENCY_HALF_LIFE_DAYS = 90.0
_VERSION_PRIORITY: dict[MemoryVersionStatus, int] = {
    "current": 0,
    "repository": 1,
    "project": 2,
    "historical": 3,
    "stale": 4,
}
_VERSION_AFFINITY: dict[MemoryVersionStatus, float] = {
    "current": 1.0,
    "repository": 0.92,
    "project": 0.9,
    "historical": 0.8,
    "stale": 0.7,
}
_VERIFICATION_RELIABILITY: dict[MemoryVerification, float] = {
    "verified": 1.0,
    "supported": 0.8,
    "unverified": 0.5,
    "disputed": 0.2,
}


class Reranker(Protocol):
    """Optional cross-encoder style reranker; scores align with documents."""

    model_id: str

    def rerank(self, query: str, documents: list[str]) -> list[float]: ...


class MemoryHit(Model):
    memory_id: UUID
    memory_kind: MemoryKind
    scope: MemoryScope
    subject_key: str
    commit: str | None
    version_status: MemoryVersionStatus
    requires_reverification: bool
    status: MemoryLifecycle
    verification_status: MemoryVerification
    confidence: float
    evidence_ids: list[UUID]
    artifact_hashes: list[str]
    source_uris: list[str]
    relevance: float
    lexical_score: float
    dense_score: float | None
    source_validity: float
    recency: float
    score: float
    created_at: datetime
    lexical_rank: int | None = None
    dense_rank: int | None = None
    rrf_score: float = 0.0
    source_version: int | None = None
    chunk_ordinal: int | None = None
    content_hash: str | None = None
    snippet: str = ""


class MemorySearchResult(Model):
    query: str
    commit: str | None
    retrieval_mode: RetrievalMode
    dense_model: str | None = None
    reranker_model: str | None = None
    degraded_reason: str | None = None
    trace: dict[str, Any] = Field(default_factory=dict)
    hits: list[MemoryHit] = Field(default_factory=list)


def source_validity(
    verification_status: MemoryVerification,
    *,
    evidence_count: int,
    artifact_count: int,
) -> float:
    """Validity of the memory's provenance, capped at 1.0."""

    value = _VERIFICATION_RELIABILITY[verification_status]
    if evidence_count > 0:
        value += 0.05
    if artifact_count > 0:
        value += 0.05
    return round(min(value, 1.0), 6)


def recency_weight(created_at: datetime, now: datetime) -> float:
    """Day-granular freshness weight; newer memories score higher."""

    age_days = max(0.0, (now - created_at).total_seconds() / 86_400.0)
    whole_days = int(age_days)
    return round(1.0 / (1.0 + whole_days / _RECENCY_HALF_LIFE_DAYS), 6)


def version_status(record: MemoryRecord, commit: str | None) -> MemoryVersionStatus:
    """Version state of a record relative to the commit being investigated."""

    if record.status == "stale":
        return "stale"
    if record.scope == "commit":
        return "current" if commit is not None and record.commit == commit else "historical"
    if record.scope == "repository":
        return "repository"
    return "project"


class MemoryRetriever:
    """Hybrid, permission-first retrieval over confirmed memories."""

    def __init__(
        self,
        settings: Settings,
        store: MemoryStore | None = None,
        *,
        embedder: Embedder | None = None,
        reranker: Reranker | None = None,
        now: Callable[[], datetime] | None = None,
    ):
        self.settings = settings
        self.store = store or MemoryStore(settings)
        if embedder is not None or reranker is not None:
            raise DomainError(
                "MEMORY_PROVIDER_MISMATCH", "Use the generation-bound index provider.", 409
            )
        self.index = IndexService(settings)
        self._clock = now or (lambda: datetime.now(UTC))

    def search_memory(
        self,
        query: str,
        *,
        scope: MemoryScope | None = None,
        commit: str | None = None,
        memory_kinds: Sequence[MemoryKind] | None = None,
        current_only: bool = False,
        wait_through_revision: int | None = None,
        timeout_seconds: float = 5,
        top_k: int = 8,
        actor: str | None = None,
    ) -> MemorySearchResult:
        """BM25 + optional dense RRF search inside the permission scope."""

        query = _require_query(query)
        top_k = _bound(top_k)
        _require_scope(scope, commit)
        trace = self.index.search_engineering(
            query,
            top_k,
            actor=self.store._actor(actor),
            kinds=memory_kinds,
            current_only=current_only,
            wait_through_revision=wait_through_revision,
            timeout_seconds=timeout_seconds,
            scope=scope,
            commit=commit,
        )
        return self._result(trace, query, commit, actor)

    def _result(
        self, trace: dict[str, Any], query: str, commit: str | None, actor: str | None
    ) -> MemorySearchResult:
        records = []
        rankings = {}
        for ranked in trace["hits"]:
            try:
                record = self.store.get(ranked["memory_id"], actor=actor)
            except DomainError as exc:
                if exc.code != "MEMORY_NOT_FOUND":
                    raise
                continue
            if record.status == "active":
                records.append(record)
                rankings[record.memory_id] = ranked
        uris = self._source_uris(records)
        now = self._clock()
        hits = []
        for record in records:
            row = rankings[record.memory_id]
            hit = self._hit(
                record,
                version=version_status(record, commit),
                relevance=row["rrf_score"],
                lexical_score=row["lexical_score"] or 0,
                dense_score=row["dense_score"],
                uris=uris.get(record.memory_id, []),
                now=now,
            )
            hits.append(
                hit.model_copy(
                    update={
                        "lexical_rank": row["lexical_rank"],
                        "dense_rank": row["dense_rank"],
                        "rrf_score": row["rrf_score"],
                        "chunk_ordinal": row["ordinal"],
                        "source_version": row["version"],
                        "snippet": row.get("snippet", ""),
                        "content_hash": row["content_hash"],
                        "score": row["rrf_score"],
                    }
                )
            )
        return MemorySearchResult(
            query=query,
            commit=commit,
            hits=hits,
            retrieval_mode=trace["mode"],
            degraded_reason=trace["degraded_reason"],
            dense_model=trace["embedding_signature"] if trace["mode"] == "hybrid" else None,
            trace={k: v for k, v in trace.items() if k not in {"hits", "dense_chunk_ids"}},
        )

    def read_memory(
        self, memory_id: UUID, *, include_inactive: bool = False, actor: str | None = None
    ) -> MemoryRecord:
        """Read one record; the store denies anything outside the actor scope."""

        return self.store.get(memory_id, actor=actor, include_inactive=include_inactive)

    def get_prior_findings(
        self,
        path: str,
        symbol: str | None = None,
        *,
        scope: MemoryScope | None = None,
        commit: str | None = None,
        top_k: int = 8,
        actor: str | None = None,
    ) -> MemorySearchResult:
        """Prior findings whose evidence points at a path or whose subject names a symbol."""

        path = _normalize_path(path)
        top_k = _bound(top_k)
        symbol = None if symbol is None or not symbol.strip() else _require_query(symbol)
        _require_scope(scope, commit)
        query = path if symbol is None else f"{path} {symbol}"
        candidates = min(_TOP_K_MAX, max(top_k * 4, top_k))
        result = self.search_memory(
            query,
            scope=scope,
            commit=commit,
            top_k=candidates,
            actor=actor,
        )
        hits = [hit for hit in result.hits if _matches_path(hit, path, symbol)]
        return result.model_copy(update={"hits": hits[:top_k]})

    def get_repository_knowledge(
        self,
        commit: str | None = None,
        *,
        top_k: int = 16,
        actor: str | None = None,
    ) -> MemorySearchResult:
        """Repository/project knowledge plus commit-scoped knowledge for one commit."""

        top_k = _bound(top_k)
        trace = self.index.search_engineering(
            "", top_k, actor=self.store._actor(actor), commit=commit, structured=True
        )
        return self._result(trace, "", commit, actor)

    def _source_uris(self, records: Sequence[MemoryRecord]) -> dict[UUID, list[str]]:
        evidence_ids = sorted({item for record in records for item in record.evidence_ids})
        if not evidence_ids:
            return {}
        with psycopg.connect(
            self.settings.database_url.get_secret_value(), row_factory=dict_row
        ) as conn:
            rows = conn.execute(
                "SELECT evidence_id::text AS evidence_id, source_uri FROM app.evidence "
                "WHERE evidence_id = ANY(%s::uuid[]) ORDER BY source_uri",
                ([str(item) for item in evidence_ids],),
            ).fetchall()
        mapping: dict[UUID, list[str]] = {}
        for row in rows:
            mapping.setdefault(UUID(row["evidence_id"]), []).append(str(row["source_uri"]))
        return {
            record.memory_id: sorted(
                {uri for item in record.evidence_ids for uri in mapping.get(item, [])}
            )
            for record in records
        }

    def _hit(
        self,
        record: MemoryRecord,
        *,
        version: MemoryVersionStatus,
        relevance: float,
        lexical_score: float,
        dense_score: float | None,
        uris: Sequence[str],
        now: datetime,
    ) -> MemoryHit:
        validity = source_validity(
            record.verification_status,
            evidence_count=len(record.evidence_ids),
            artifact_count=len(record.artifact_hashes),
        )
        recency = recency_weight(record.created_at, now)
        score = _final_score(
            relevance=relevance,
            confidence=record.confidence,
            validity=validity,
            recency=recency,
            version=version,
        )
        return MemoryHit(
            memory_id=record.memory_id,
            memory_kind=record.memory_kind,
            scope=record.scope,
            subject_key=record.subject_key,
            commit=record.commit,
            version_status=version,
            requires_reverification=version in {"historical", "stale"},
            status=record.status,
            verification_status=record.verification_status,
            confidence=record.confidence,
            evidence_ids=list(record.evidence_ids),
            artifact_hashes=list(record.artifact_hashes),
            source_uris=list(uris),
            relevance=round(relevance, 6),
            lexical_score=round(lexical_score, 6),
            dense_score=None if dense_score is None else round(dense_score, 6),
            source_validity=validity,
            recency=recency,
            score=score,
            created_at=record.created_at,
        )


def _require_query(value: str) -> str:
    text = value.strip()
    if not 1 <= len(text) <= 2_000:
        raise DomainError("MEMORY_QUERY_INVALID", "query must be 1 to 2000 characters", 400)
    return text


def _normalize_path(value: str) -> str:
    path = _require_query(value).replace("\\", "/")
    if path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _bound(value: int) -> int:
    if not 1 <= value <= _TOP_K_MAX:
        raise DomainError("MEMORY_BOUND_INVALID", f"top_k must be between 1 and {_TOP_K_MAX}", 400)
    return value


def _require_scope(scope: MemoryScope | None, commit: str | None) -> None:
    if scope == "commit" and commit is None:
        raise DomainError("MEMORY_SCOPE_INVALID", "commit scope requires a commit", 400)
    if scope is not None and scope != "commit" and commit is not None:
        raise DomainError(
            "MEMORY_SCOPE_INVALID", "a commit cannot accompany a non-commit scope", 400
        )


def _final_score(
    *,
    relevance: float,
    confidence: float,
    validity: float,
    recency: float,
    version: MemoryVersionStatus,
) -> float:
    return round(
        relevance * (0.5 + 0.5 * confidence) * validity * recency * _VERSION_AFFINITY[version],
        6,
    )


def _matches_path(hit: MemoryHit, path: str, symbol: str | None) -> bool:
    lowered = path.lower()
    if any(lowered in uri.replace("\\", "/").lower() for uri in hit.source_uris):
        return True
    if lowered in hit.subject_key.lower():
        return True
    return symbol is not None and symbol.lower() in hit.subject_key.lower()
