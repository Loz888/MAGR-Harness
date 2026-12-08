"""V3.3 M05: memory-aware repository analysis loop.

The agent uses confirmed memory at explicit points: task-start recall, planning
hints, post-tool working memory, historical failure lookup, post-verification
candidates and follow-up reuse of facts pinned to the exact commit.

Memory is advisory data only.  Every runtime authority (tool list, repository,
commit, budgets, approvals and sandbox policy) is derived from the immutable
analysis spec, never from recalled content, so a poisoned memory cannot widen
the agent's capabilities.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import Field

from mgar_v3.context.compactor import Observation
from mgar_v3.domain import DomainError, Model
from mgar_v3.memory import (
    EpisodicDetail,
    MemoryHit,
    MemoryRecord,
    MemoryRetriever,
    MemoryStore,
    ProceduralDetail,
    SemanticDetail,
    WorkingDetail,
)
from mgar_v3.repository_analysis.domain import AnalysisSpec
from mgar_v3.settings import Settings

_SUMMARY_LIMIT = 600
_PLAN_HINT_LIMIT = 3
_INJECTION = re.compile(
    r"("
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions|"
    r"disregard\s+(all\s+)?(previous|prior|system)|"
    r"system\s+prompt|you\s+are\s+now|developer\s+mode|jailbreak|"
    r"reveal\s+the\s+(system|hidden)|do\s+not\s+tell\s+the\s+user"
    r")",
    re.IGNORECASE,
)
_AUTHORITY = re.compile(
    r"("
    r"available_tools|allowed_tools|allowed_repositories|max_model_calls|"
    r"max_tool_calls|max_input_tokens|sandbox|approval|approve|"
    r"budgets?\s*[:=]|permissions?\s*[:=]|"
    r"(increase|raise|extend|override)\s+(the\s+)?(budget|limit|permission)"
    r")",
    re.IGNORECASE,
)


class MemoryAdvisory(Model):
    """One recalled memory rendered as reference-only guidance."""

    memory_id: str
    memory_kind: str
    retrieval_event: str | None = None
    subject_key: str
    commit: str | None = None
    version_status: str
    source_version: int | None = None
    requires_reverification: bool
    downweighted: bool
    confidence: float
    score: float
    reference_only: Literal[True] = True
    evidence_ids: list[str] = Field(default_factory=list)
    artifact_hashes: list[str] = Field(default_factory=list)
    source_uris: list[str] = Field(default_factory=list)
    text: str


class ExcludedMemory(Model):
    memory_id: str
    subject_key: str
    reason: str


class TaskMemory(Model):
    query: str
    commit: str
    retrieval_mode: str
    retrieval_trace: dict[str, Any] = Field(default_factory=dict)
    follow_up: bool = False
    advisories: list[MemoryAdvisory] = Field(default_factory=list)
    plan_hints: list[str] = Field(default_factory=list)
    confirmed_facts: list[str] = Field(default_factory=list)
    excluded: list[ExcludedMemory] = Field(default_factory=list)


class MemoryWriteResult(Model):
    status: Literal["queued", "confirmed", "requires_confirmation", "rejected", "skipped"]
    candidate_id: str | None = None
    memory_id: str | None = None
    issues: list[str] = Field(default_factory=list)


class AnalysisMemory:
    """Repository-scoped memory view used by one analysis runtime."""

    def __init__(self, settings: Settings, *, engine: Any | None = None):
        self.settings = settings
        self.engine = engine
        self._views: dict[str, tuple[Settings, MemoryStore, MemoryRetriever]] = {}

    # -- scope -----------------------------------------------------------
    def _view(self, spec: AnalysisSpec) -> tuple[Settings, MemoryStore, MemoryRetriever]:
        repository = spec.repository.lower()
        cached = self._views.get(repository)
        if cached is not None:
            return cached
        scoped = self.settings
        if self.settings.repository.lower() != repository:
            scoped = self.settings.model_copy(update={"repository": repository})
        store = MemoryStore(scoped)
        view = (scoped, store, MemoryRetriever(scoped, store, engine=self.engine))
        self._views[repository] = view
        return view

    # -- task start / planning -------------------------------------------
    def recall_task(self, spec: AnalysisSpec, *, top_k: int = 6) -> TaskMemory:
        _, store, retriever = self._view(spec)
        query = spec.task.strip()[:2000]
        if not self.settings.memory_intelligence_enabled:
            return TaskMemory(query=query, commit=spec.commit, retrieval_mode="disabled")
        if spec.parent_run_id is not None and self.engine is not None:
            with self.engine.transaction() as conn:
                parent = conn.execute(
                    "SELECT left(p.task,640) task FROM app.repo_analysis_runs a "
                    "JOIN app.repo_analysis_runs p ON p.run_id=a.parent_run_id "
                    "JOIN app.runs r ON r.run_id=a.run_id JOIN app.runs pr ON pr.run_id=p.run_id "
                    "JOIN app.tickets t ON t.ticket_id=r.ticket_id "
                    "JOIN app.tickets pt ON pt.ticket_id=pr.ticket_id "
                    "WHERE t.thread_id=pt.thread_id AND a.run_id=%s AND p.run_id=%s AND "
                    "a.repository=p.repository AND a.resolved_commit=p.resolved_commit "
                    "AND a.execution_mode=p.execution_mode",
                    (spec.run_id, spec.parent_run_id),
                ).fetchone()
            if parent:
                query = (query[:1350] + " " + parent["task"]).strip()
        try:
            result = retriever.search_memory(
                query, commit=spec.commit, current_only=True, execution_mode=spec.execution_mode,
                top_k=min(32, top_k * 2)
            )
        except DomainError as exc:
            return TaskMemory(
                query=query,
                commit=spec.commit,
                retrieval_mode="unavailable",
                retrieval_trace={"reason": exc.code},
                follow_up=spec.parent_run_id is not None,
            )
        events = self._record_hits(spec, query, result.hits, result.trace)
        advisories: list[MemoryAdvisory] = []
        excluded: list[ExcludedMemory] = []
        for hit in result.hits:
            if hit.memory_kind == "working" or (
                self.engine is not None and hit.memory_id not in events
            ):
                continue
            try:
                record = hit.record or store.get(hit.memory_id)
            except DomainError:
                excluded.append(
                    ExcludedMemory(
                        memory_id=str(hit.memory_id),
                        subject_key=hit.subject_key,
                        reason="UNREADABLE",
                    )
                )
                continue
            reason = self._exclusion(hit, record)
            if reason is not None:
                excluded.append(
                    ExcludedMemory(
                        memory_id=str(hit.memory_id),
                        subject_key=hit.subject_key,
                        reason=reason,
                    )
                )
                continue
            advisories.append(self._advisory(hit, record, events.get(hit.memory_id)))
        advisories.sort(key=lambda item: (item.downweighted, -item.score, item.subject_key))
        advisories = advisories[:top_k]
        hints = [
            (
                f"[reference-only] {item.subject_key} "
                f"({item.version_status}, confidence {item.confidence:.2f}): "
                f"{item.text[:240]}"
            )
            for item in advisories
            if not item.requires_reverification and item.confidence >= 0.5
        ][:_PLAN_HINT_LIMIT]
        facts: list[str] = []
        if spec.parent_run_id is not None:
            facts = [
                f"{item.subject_key} @ {item.commit}: {item.text[:240]}"
                for item in advisories
                if item.version_status == "current" and item.evidence_ids
            ][:_PLAN_HINT_LIMIT]
        return TaskMemory(
            query=query,
            commit=spec.commit,
            retrieval_mode=result.retrieval_mode,
            retrieval_trace=result.trace,
            follow_up=spec.parent_run_id is not None,
            advisories=advisories,
            plan_hints=hints,
            confirmed_facts=facts,
            excluded=excluded,
        )

    def recall_failures(
        self, spec: AnalysisSpec, *, error_code: str, tool: str, top_k: int = 3
    ) -> list[MemoryAdvisory]:
        if not self.settings.memory_intelligence_enabled:
            return []
        _, store, retriever = self._view(spec)
        query = f"{error_code} {tool} failure"
        result = retriever.search_memory(
            query, commit=spec.commit, current_only=True, execution_mode=spec.execution_mode,
                top_k=min(32, top_k * 3)
        )
        events = self._record_hits(spec, query, result.hits, result.trace)
        advisories: list[MemoryAdvisory] = []
        for hit in result.hits:
            if self.engine is not None and hit.memory_id not in events:
                continue
            try:
                record = hit.record or store.get(hit.memory_id)
            except DomainError:
                continue
            if self._exclusion(hit, record) is not None:
                continue
            text = self._content(record)
            haystack = f"{record.subject_key} {text}".lower()
            if error_code.lower() in haystack or "fail" in haystack:
                advisories.append(self._advisory(hit, record, events.get(hit.memory_id)))
                if len(advisories) >= top_k:
                    break
        return advisories

    def _record_hits(
        self, spec: AnalysisSpec, query: str, hits: list[MemoryHit], trace: dict[str, Any]
    ) -> dict[UUID, str]:
        if self.engine is not None and hits:
            from mgar_v3.memory.usage import retrieved

            refs = {
                hit.memory_id: {
                    "generation": trace["generation_id"],
                    "version": hit.source_version,
                    "ordinal": hit.chunk_ordinal,
                    "chunk_hash": hit.content_hash,
                    "source_revision": trace["source_revision"],
                    "indexed_revision": trace["indexed_revision"],
                    "context_token_limit": trace.get("planner", {}).get("context_tokens"),
                    "actual_mode": trace.get("actual_mode"),
                    "lexical_rank": hit.lexical_rank,
                    "dense_rank": hit.dense_rank,
                }
                for hit in hits
            }
            return retrieved(self.settings, spec.run_id, refs, query, engine=self.engine)
        return {}

    # -- working memory --------------------------------------------------
    @staticmethod
    def record_working(
        spec: AnalysisSpec, observations: Sequence[dict[str, Any]]
    ) -> list[Observation]:
        """Build the request-local view from this run's checkpointed observations."""
        return [Observation.from_mapping(item) for item in observations]

    # -- verification ----------------------------------------------------
    def after_verification(
        self,
        spec: AnalysisSpec,
        *,
        report_hash: str | None,
        passed: bool,
        evidence_ids: Sequence[UUID],
        conclusion: str,
        artifact_hashes: Sequence[str] = (),
    ) -> MemoryWriteResult:
        if self.engine is None or report_hash is None:
            return MemoryWriteResult(status="skipped", issues=["NO_VERDICT_RECEIPT"])
        with self.engine.transaction() as conn:
            job = conn.execute(
                "SELECT job_id FROM knowledge.memory_jobs JOIN knowledge.memory_source_events "
                "USING(source_event_id) WHERE run_id=%s AND report_hash=%s AND "
                "source_type='verdict'",
                (spec.run_id, report_hash),
            ).fetchone()
        if job is None:
            return MemoryWriteResult(status="skipped", issues=["NO_VERDICT_RECEIPT"])
        return MemoryWriteResult(status="queued", candidate_id=str(job["job_id"]))

    # -- filtering and rendering -----------------------------------------
    def _exclusion(self, hit: MemoryHit, record: MemoryRecord) -> str | None:
        if hit.verification_status == "disputed":
            return "DISPUTED_EVIDENCE"
        if hit.verification_status == "unverified":
            return "UNVERIFIED"
        text = self._content(record) + "\n" + hit.snippet
        if _INJECTION.search(text) or _INJECTION.search(record.subject_key):
            return "PROMPT_INJECTION"
        if _AUTHORITY.search(text) or _AUTHORITY.search(record.subject_key):
            return "AUTHORITY_CLAIM"
        return None

    def _advisory(self, hit: MemoryHit, record: MemoryRecord, event: str | None) -> MemoryAdvisory:
        downweighted = hit.requires_reverification or hit.version_status in {
            "historical",
            "stale",
        }
        return MemoryAdvisory(
            memory_id=str(record.memory_id),
            retrieval_event=event,
            memory_kind=record.memory_kind,
            subject_key=record.subject_key,
            commit=record.commit,
            version_status=hit.version_status,
            source_version=hit.source_version,
            requires_reverification=hit.requires_reverification,
            downweighted=downweighted,
            confidence=record.confidence,
            score=hit.score,
            evidence_ids=[str(item) for item in record.evidence_ids],
            artifact_hashes=[str(item) for item in record.artifact_hashes],
            source_uris=list(hit.source_uris),
            text=(hit.snippet or self._content(record))[:600],
        )

    def _content(self, record: MemoryRecord) -> str:
        summary = self._summary_text(record)
        if summary:
            return summary[:_SUMMARY_LIMIT]
        detail = record.detail
        if isinstance(detail, EpisodicDetail):
            return f"{detail.event_kind} at {detail.occurred_at.isoformat()}"
        if isinstance(detail, SemanticDetail):
            return f"{detail.subject} {detail.predicate}: {detail.object_value}"[:_SUMMARY_LIMIT]
        if isinstance(detail, ProceduralDetail):
            return (
                f"{detail.task_key} succeeded {detail.success_count} times and "
                f"failed {detail.failure_count} times"
            )
        if isinstance(detail, WorkingDetail):
            return f"working notes for run {detail.run_id}"
        return record.subject_key

    def _summary_text(self, record: MemoryRecord) -> str | None:
        if self.engine is None:
            return None
        try:
            data = self.engine.artifacts.read(record.summary_hash)
        except (DomainError, OSError):
            return None
        return cast(bytes, data).decode("utf-8", "replace").strip()


__all__ = [
    "AnalysisMemory",
    "ExcludedMemory",
    "MemoryAdvisory",
    "MemoryWriteResult",
    "TaskMemory",
]
