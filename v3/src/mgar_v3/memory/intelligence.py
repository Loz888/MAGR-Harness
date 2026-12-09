"""Govern project memory using the existing Engine connection and exact owner review."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from mgar_v3.coordination.engine import Engine
from mgar_v3.domain import DomainError, digest
from mgar_v3.memory import extraction, jobs, observation
from mgar_v3.memory.intelligence_models import LifecycleInput, ReviewBinding, ReviewInput
from mgar_v3.memory.model import EpisodicDetail, MemoryDraft, ProceduralDetail, SemanticDetail
from mgar_v3.memory.store import MemoryStore
from mgar_v3.memory.write import contains_memory_secret, unsafe_memory_text
from mgar_v3.settings import Settings

Row = dict[str, Any]
Fence = Callable[[jobs.Connection], None]
SCOPE = ("project_id", "repository", "actor", "execution_mode", "commit_sha")


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sensitive(text: str) -> bool:
    return contains_memory_secret(text) or unsafe_memory_text(text)


def audit(conn: jobs.Connection, cid: UUID, event: str, **details: Any) -> None:
    conn.execute(
        "INSERT INTO knowledge.memory_governance_events(candidate_id,event,details) "
        "VALUES(%s,%s,%s)",
        (cid, event, Jsonb(details)),
    )


def assert_owner(conn: jobs.Connection, cookie: str, csrf: str) -> UUID:
    if not cookie or not csrf:
        raise DomainError(
            "MEMORY_OWNER_REQUIRED", "A current Owner browser session is required", 403
        )
    row = conn.execute(
        "SELECT a.user_id FROM app.web_sessions s JOIN app.web_accounts a USING(user_id) "
        "WHERE s.token_hash=%s AND s.csrf_token=%s AND "
        "s.expires_at>clock_timestamp() AND a.is_owner "
        "FOR SHARE OF s,a",
        (hashlib.sha256(cookie.encode()).hexdigest(), csrf),
    ).fetchone()
    if not row:
        raise DomainError("MEMORY_OWNER_REQUIRED", "Owner session or CSRF is no longer valid", 403)
    return UUID(str(row["user_id"]))


class MemoryIntelligence:
    def __init__(self, engine: Engine, settings: Settings):
        self.engine = engine
        self.settings = settings
        self.store = MemoryStore(settings)

    def _observe(self, source: UUID, fence: Fence | None = None) -> tuple[Row, Row]:
        with self.engine.transaction() as conn:
            if fence:
                fence(conn)
            snapshot = observation.snapshot(conn, self.settings, source)
        fields = observation.fields(snapshot, self.engine.artifacts)
        return snapshot, {
            "fields": fields,
            "outcome": snapshot["row"]["outcome"],
            "source_event_hash": snapshot["fingerprint"],
        }

    def extract(
        self,
        source_event_id: UUID,
        *,
        send: extraction.Send | None = None,
        fence: Fence | None = None,
    ) -> list[Row]:
        snap, env = self._observe(source_event_id, fence)
        if send is None:
            status = env["fields"]["host_status"]
            facts = [{"source_ref": "host_status", "quote": status, "claim": status}]
            if task_context := env["fields"].get("task_context"):
                facts.append(
                    {"source_ref": "task_context", "quote": task_context, "claim": task_context}
                )
            represented = set()
            for evidence in snap["metadata"]["evidence"]:
                quote = evidence["quote"]
                key = "evidence:" + evidence["evidence_id"]
                if (
                    quote
                    and (key, quote) not in represented
                    and quote in env["fields"].get(key, "")
                    and sum(len(f["quote"]) + 1 for f in facts) + len(quote) <= 2000
                ):
                    facts.append({"source_ref": key, "quote": quote, "claim": quote})
                    represented.add((key, quote))
                    if len(represented) == 4:
                        break
            proposals = [
                extraction.Proposal.model_validate(
                    {
                        "proposed_kind": "episodic",
                        "outcome": env["outcome"],
                        "summary": "\n".join(f["quote"] for f in facts),
                        "facts": facts,
                    }
                )
            ]
            origin = "host"
        else:
            from mgar_v3.memory.governed_model import generate

            proposals = generate(self, source_event_id, snap, env, send, fence).candidates
            origin = "model"
        return [
            self._submit(snap, env, p, origin, f"{origin}:v1:{i}", fence)
            for i, p in enumerate(proposals)
        ]

    def propose(
        self, source_event_id: UUID, proposal: extraction.Proposal, idempotency_key: str
    ) -> Row:
        snap, env = self._observe(source_event_id)
        return self._submit(
            snap, env, proposal, "submitted", "submitted:" + digest(idempotency_key), None
        )

    def _submit(
        self,
        snap: Row,
        env: Row,
        p: extraction.Proposal,
        origin: str,
        key: str,
        fence: Fence | None,
    ) -> Row:
        if p.proposed_kind == "working":
            return {"status": "ephemeral", "kind": "working"}
        meta = snap["metadata"]
        src = snap["row"]
        payload = p.model_dump(mode="json")
        exact = digest(payload)
        forbidden = sensitive(canonical(payload).decode())
        status, issue = extraction.admission(p, env)
        if origin != "host" and any(f.source_ref == "task_context" for f in p.facts):
            status, issue = "rejected", "UNTRUSTED_TASK_CONTEXT"
        if p.method:
            from mgar_v3.memory.recipes import _criteria

            try:
                path, quote = _criteria(p.method)
                if any(
                    step.source_event not in {"source", str(src["source_event_id"])}
                    for step in p.method.steps
                ):
                    status, issue = "rejected", "FORGED_RECIPE_SOURCE"
                elif (
                    not any(
                        fact.quote == quote
                        and fact.source_ref == "evidence:" + ref["evidence_id"]
                        and ref["source_uri"]
                        == f"github://{src['repository']}@{src['commit_sha']}/{path}"
                        for fact in p.facts
                        for ref in meta["evidence"]
                    )
                    or p.method.purpose != p.summary
                ):
                    status, issue = "rejected", "UNSUPPORTED_RECIPE_SOURCE"
            except DomainError as exc:
                status, issue = "rejected", exc.code
        if forbidden:
            status, issue = "rejected", "SENSITIVE_CONTENT"
        valid = status == "accepted" or (
            status == "pending_validation" and issue == "PROMOTION_REQUIRED"
        )
        if not valid:
            # An ungrounded or prohibited body never lands in audit, CAS or a persisted candidate.
            payload = {"withheld": True}
        method = p.method.model_dump(mode="json") if p.method else None
        rh = digest(method or {}) if p.proposed_kind == "procedural" else None
        summary = p.summary.encode()
        summary_hash = hashlib.sha256(summary).hexdigest()
        if valid:
            self.engine.artifacts.put(summary)
            if method:
                self.engine.artifacts.put(canonical(method))
        topic = p.subject_key or (
            digest([p.triple.subject, p.triple.predicate])
            if p.triple
            else digest([p.method.purpose])
            if p.method
            else str(src["run_id"] or meta["task_id"])
        )
        identity = "v2:" + meta["execution_mode"] + ":" + digest([p.proposed_kind, topic])
        content = digest(
            [p.proposed_kind, p.summary, p.triple.model_dump() if p.triple else None, rh]
        )
        with self.engine.transaction() as conn:
            if fence:
                fence(conn)
            if (
                observation.snapshot(conn, self.settings, src["source_event_id"])["fingerprint"]
                != snap["fingerprint"]
            ):
                raise DomainError(
                    "MEMORY_SOURCE_CHANGED", "Source fingerprint changed during extraction"
                )
            existing = conn.execute(
                "SELECT * FROM knowledge.review_candidates WHERE source_event_id=%s "
                "AND idempotency_key=%s",
                (src["source_event_id"], key),
            ).fetchone()
            if existing:
                if (
                    existing["candidate_digest"] != exact
                    or existing["source_fingerprint"] != snap["fingerprint"]
                ):
                    raise DomainError(
                        "MEMORY_IDEMPOTENCY_CONFLICT", "Key already binds another proposal"
                    )
                return existing
            pred = self._current(conn, identity, src["commit_sha"], p.proposed_kind)
            is_duplicate = (
                pred is not None and pred["status"] == "active" and pred["content_hash"] == content
            )
            issues = [] if valid else [issue or "UNVERIFIED"]
            if not valid:
                state, risk = "rejected", "unacceptable"
            elif is_duplicate and origin == "host":
                state, risk = "duplicate", "low"
            elif method:
                state, risk = "awaiting_evidence", "high"
                issues = ["RECIPE_SUPPORT_REQUIRED"]
            elif pred and not is_duplicate:
                state, risk = "conflict", "high"
                issues = ["PREDECESSOR_CONFLICT"]
            elif origin == "host":
                state, risk = "pending", "low"
            else:
                state, risk = "awaiting_approval", "high"
                issues = ["UNTRUSTED_INFERENCE"]
            row = conn.execute(
                "INSERT INTO knowledge.review_candidates(source_event_id,idempotency_key,"
                "project_id,repository,actor,execution_mode,commit_sha,kind,subject_key,candidate_digest,"
                "content_hash,summary_hash,recipe_hash,source_fingerprint,payload,observation,origin,risk,"
                "status,issues,predecessor_id,formal_id) VALUES("
                + ",".join(["%s"] * 22)
                + ") RETURNING *",
                (
                    src["source_event_id"],
                    key,
                    *jobs.scope(self.settings),
                    meta["execution_mode"],
                    src["commit_sha"],
                    p.proposed_kind,
                    identity,
                    exact,
                    content,
                    summary_hash,
                    rh,
                    snap["fingerprint"],
                    Jsonb(payload),
                    Jsonb(meta),
                    origin,
                    risk,
                    state,
                    issues,
                    pred["memory_id"] if pred else None,
                    pred["memory_id"] if pred and state == "duplicate" else None,
                ),
            ).fetchone()
            assert row
            audit(conn, row["candidate_id"], state, reasons=issues)
            if state == "pending":
                return self._accept(conn, row, p, snap)
            if state == "duplicate":
                self._link(conn, row)
            return row

    def _current(
        self, conn: jobs.Connection, subject: str, commit: str | None, kind: str
    ) -> Row | None:
        # Serialize concurrent first versions as well as updates across daemon instances.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (digest([*jobs.scope(self.settings), kind, subject, commit]),),
        )
        return conn.execute(
            "SELECT m.memory_id,m.status,c.content_hash FROM knowledge.memory_records m "
            "LEFT JOIN knowledge.review_candidates c ON "
            "c.formal_id=m.memory_id AND c.status='accepted' "
            "WHERE (m.project_id,m.repository,m.actor,m.memory_kind,"
            "m.subject_key)=(%s,%s,%s,%s,%s) "
            "AND m.status IN ('active','stale') AND m.commit_sha IS NOT DISTINCT FROM %s "
            "FOR UPDATE OF m",
            (*jobs.scope(self.settings), kind, subject, commit),
        ).fetchone()

    def _get(self, conn: jobs.Connection, cid: UUID) -> Row:
        row = conn.execute(
            "SELECT * FROM knowledge.review_candidates WHERE candidate_id=%s AND "
            "(project_id,repository,actor)=(%s,%s,%s) FOR UPDATE",
            (cid, *jobs.scope(self.settings)),
        ).fetchone()
        if not row:
            raise DomainError(
                "MEMORY_CANDIDATE_NOT_FOUND", "Candidate unavailable in this scope", 404
            )
        return row

    def get(self, cid: UUID) -> Row:
        with self.engine.transaction() as conn:
            row = self._get(conn, cid)
            lifecycle = conn.execute(
                "SELECT status FROM knowledge.memory_records WHERE memory_id=%s",
                (row["formal_id"],),
            ).fetchone()
            row["formal_status"] = lifecycle["status"] if lifecycle else None
            row["source_revoked"] = bool(
                conn.execute(
                    "SELECT 1 FROM knowledge.memory_source_revocations WHERE source_event_id=%s",
                    (row["source_event_id"],),
                ).fetchone()
            )
            row["reviews"] = conn.execute(
                "SELECT decision,reviewer_id,reason,reviewed_at,reviewed_revision "
                "FROM knowledge.memory_reviews WHERE candidate_id=%s ORDER BY reviewed_at",
                (cid,),
            ).fetchall()
            row["support"] = self._support(conn, row) if row["kind"] == "procedural" else []
            old = conn.execute(
                "SELECT summary_hash,status FROM knowledge.memory_records WHERE memory_id=%s",
                (row["predecessor_id"],),
            ).fetchone()
        if old:
            old["text"] = self.engine.artifacts.read(old["summary_hash"]).decode()[:2000]
        row["predecessor"] = old
        return row

    def listing(self, limit: int = 40, offset: int = 0) -> list[Row]:
        with self.engine.transaction() as conn:
            return conn.execute(
                "SELECT candidate_id,kind,status,risk,revision,subject_key,created_at "
                "FROM knowledge.review_candidates WHERE (project_id,repository,actor)=(%s,%s,%s) "
                "ORDER BY created_at DESC,candidate_id LIMIT %s OFFSET %s",
                (*jobs.scope(self.settings), min(max(limit, 1), 100), max(0, offset)),
            ).fetchall()

    @staticmethod
    def _support(conn: jobs.Connection, row: Row) -> list[Row]:
        from mgar_v3.memory.recipes import support

        return support(conn, row["candidate_id"])

    def _accept(self, conn: jobs.Connection, row: Row, p: extraction.Proposal, snap: Row) -> Row:
        src = snap["row"]
        detail: EpisodicDetail | SemanticDetail | ProceduralDetail
        if p.triple:
            detail = SemanticDetail(**p.triple.model_dump())
        elif p.method:
            detail = ProceduralDetail(
                task_key=row["subject_key"],
                recipe_hash=row["recipe_hash"],
                success_count=len(self._support(conn, row)),
            )
        elif src["source_type"] == "general":
            detail = EpisodicDetail(
                general_task_id=src["envelope"]["task_id"],
                general_revision=src["envelope"]["revision"],
                event_kind="general",
                occurred_at=src["created_at"],
            )
        else:
            detail = EpisodicDetail(
                ticket_id=src["ticket_id"],
                run_id=src["run_id"],
                event_kind=src["source_type"],
                occurred_at=src["created_at"],
            )
        for h, raw in [(row["summary_hash"], p.summary.encode())] + (
            [(row["recipe_hash"], canonical(p.method.model_dump(mode="json")))] if p.method else []
        ):
            conn.execute(
                "INSERT INTO app.artifacts(content_hash,byte_count) VALUES(%s,%s) "
                "ON CONFLICT DO NOTHING",
                (h, len(raw)),
            )
        references = {f.source_ref for f in p.facts}
        evidence = [
            UUID(eid)
            for eid in dict.fromkeys(e["evidence_id"] for e in snap["metadata"]["evidence"])
            if "evidence:" + eid in references
        ]
        draft = MemoryDraft(
            memory_kind=detail.kind,
            project_id=row["project_id"],
            repository=row["repository"],
            actor=row["actor"],
            scope="commit" if row["commit_sha"] else "repository",
            commit=row["commit_sha"],
            subject_key=row["subject_key"],
            summary_hash=row["summary_hash"],
            evidence_ids=evidence,
            artifact_hashes=[h for h in (src["report_hash"], row["recipe_hash"]) if h],
            verification_status="supported",
            detail=detail,
        )
        self.store._check_references(conn, draft)
        mid = uuid4()
        if row["predecessor_id"]:
            conn.execute(
                "UPDATE knowledge.memory_records SET status='superseded',superseded_by=%s "
                "WHERE memory_id=%s AND status IN ('active','stale')",
                (mid, row["predecessor_id"]),
            )
        self.store._insert(conn, mid, draft)
        result = conn.execute(
            "UPDATE knowledge.review_candidates SET status='accepted',formal_id=%s,"
            "revision=revision+1 WHERE candidate_id=%s RETURNING *",
            (mid, row["candidate_id"]),
        ).fetchone()
        assert result
        self._link(conn, result)
        if p.proposed_kind == "episodic" and evidence:
            from mgar_v3.memory.usage import register_origin

            register_origin(conn, src, mid, p, evidence_ids=evidence)
        audit(conn, row["candidate_id"], "accepted", memory_id=str(mid))
        return result

    @staticmethod
    def _link(conn: jobs.Connection, row: Row) -> None:
        conn.execute(
            "INSERT INTO knowledge.memory_candidate_sources VALUES(%s,%s,%s,%s)",
            (row["formal_id"], row["candidate_id"], row["source_event_id"], row["execution_mode"]),
        )

    def review(self, cid: UUID, decision: ReviewInput, *, cookie: str, csrf: str) -> Row:
        if sensitive(decision.reason):
            raise DomainError("MEMORY_REASON_REJECTED", "Unsafe audit reason", 422)
        with self.engine.transaction() as conn:
            assert_owner(conn, cookie, csrf)
            initial = self._get(conn, cid)
        if initial["status"] not in {"awaiting_approval", "conflict", "awaiting_evidence"}:
            raise DomainError("MEMORY_REVIEW_STATE", "Candidate is not reviewable")
        snap, env = self._observe(initial["source_event_id"])
        proposal = extraction.Proposal.model_validate(initial["payload"])
        if self.engine.artifacts.read(initial["summary_hash"]) != proposal.summary.encode() or (
            proposal.method
            and self.engine.artifacts.read(initial["recipe_hash"])
            != canonical(proposal.method.model_dump(mode="json"))
        ):
            raise DomainError("MEMORY_CONTENT_CHANGED", "Prepared content changed")
        with self.engine.transaction() as conn:
            owner = assert_owner(conn, cookie, csrf)
            row = self._get(conn, cid)
            live = observation.snapshot(conn, self.settings, row["source_event_id"])
            pred = self._current(conn, row["subject_key"], row["commit_sha"], row["kind"])
            predecessor = pred["memory_id"] if pred else None
            if (
                row["status"] not in {"awaiting_approval", "conflict", "awaiting_evidence"}
                or decision.candidate_digest != row["candidate_digest"]
                or decision.revision != row["revision"]
                or decision.source_fingerprint != row["source_fingerprint"]
                or live["fingerprint"] != row["source_fingerprint"]
                or snap["fingerprint"] != live["fingerprint"]
                or decision.scope.model_dump() != {k: row[k] for k in SCOPE}
                or predecessor != decision.predecessor_id
                or predecessor != row["predecessor_id"]
                or not conn.execute(
                    "SELECT 1 WHERE %s>clock_timestamp()", (row["expires_at"],)
                ).fetchone()
            ):
                raise DomainError(
                    "MEMORY_REVIEW_STALE", "Refresh the exact candidate and predecessor"
                )
            state, issue = extraction.admission(proposal, env)
            if state != "accepted" and not (proposal.method and issue == "PROMOTION_REQUIRED"):
                raise DomainError("MEMORY_EVIDENCE_INVALID", "Candidate failed source validation")
            if (
                decision.decision == "approve"
                and proposal.method
                and len(self._support(conn, row)) < 3
            ):
                raise DomainError(
                    "MEMORY_RECIPE_SUPPORT_REQUIRED", "Three independent verified tasks required"
                )
            conn.execute(
                "INSERT INTO knowledge.memory_reviews(candidate_id,"
                "reviewed_revision,candidate_digest,"
                "source_fingerprint,predecessor_id,scope,decision,reviewer_id,reason) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    cid,
                    row["revision"],
                    row["candidate_digest"],
                    live["fingerprint"],
                    predecessor,
                    Jsonb(decision.scope.model_dump()),
                    decision.decision,
                    owner,
                    decision.reason,
                ),
            )
            if decision.decision == "approve":
                if (
                    pred
                    and pred["status"] == "active"
                    and pred["content_hash"] == row["content_hash"]
                ):
                    duplicate = conn.execute(
                        "UPDATE knowledge.review_candidates SET status='duplicate',formal_id=%s,"
                        "revision=revision+1 WHERE candidate_id=%s RETURNING *",
                        (predecessor, cid),
                    ).fetchone()
                    assert duplicate
                    self._link(conn, duplicate)
                    audit(conn, cid, "duplicate", memory_id=str(predecessor), reviewer=str(owner))
                    return duplicate
                return self._accept(conn, row, proposal, snap)
            result = conn.execute(
                "UPDATE knowledge.review_candidates SET status='rejected',revision=revision+1,"
                "issues=ARRAY['OWNER_REJECTED'] WHERE candidate_id=%s RETURNING *",
                (cid,),
            ).fetchone()
            assert result
            audit(conn, cid, "rejected", reviewer=str(owner))
            return result

    def reconsider(self, cid: UUID, binding: ReviewBinding, *, cookie: str, csrf: str) -> Row:
        with self.engine.transaction() as conn:
            owner = assert_owner(conn, cookie, csrf)
            row = self._get(conn, cid)
            if row["status"] not in {"conflict", "awaiting_approval", "awaiting_evidence"} or (
                row["revision"] != binding.revision
                or row["candidate_digest"] != binding.candidate_digest
                or row["source_fingerprint"] != binding.source_fingerprint
                or row["predecessor_id"] != binding.predecessor_id
                or binding.scope.model_dump() != {k: row[k] for k in SCOPE}
            ):
                raise DomainError("MEMORY_REVIEW_STALE", "Candidate binding changed")
            snap = observation.snapshot(conn, self.settings, row["source_event_id"])
            if snap["fingerprint"] != row["source_fingerprint"]:
                raise DomainError(
                    "MEMORY_SOURCE_CHANGED", "Immutable proposal requires a new source"
                )
            pred = self._current(conn, row["subject_key"], row["commit_sha"], row["kind"])
            divergent = pred and (
                pred["status"] != "active" or pred["content_hash"] != row["content_hash"]
            )
            status = "conflict" if divergent else "awaiting_approval"
            if row["kind"] == "procedural" and len(self._support(conn, row)) < 3:
                status = "awaiting_evidence"
            result = conn.execute(
                "UPDATE knowledge.review_candidates SET predecessor_id=%s,status=%s,"
                "revision=revision+1,expires_at=now()+interval '24 hours' "
                "WHERE candidate_id=%s RETURNING *",
                (pred and pred["memory_id"], status, cid),
            ).fetchone()
            assert result
            audit(conn, cid, "reconsidered", revision=result["revision"], reviewer=str(owner))
            return result

    def lifecycle(self, mid: UUID, body: LifecycleInput, *, cookie: str, csrf: str) -> Row:
        if sensitive(body.reason):
            raise DomainError("MEMORY_REASON_REJECTED", "Unsafe audit reason", 422)
        with self.engine.transaction() as conn:
            owner = assert_owner(conn, cookie, csrf)
            row = conn.execute(
                "SELECT c.candidate_id,m.status FROM knowledge.memory_records m "
                "JOIN knowledge.review_candidates c ON "
                "c.formal_id=m.memory_id AND c.status='accepted' "
                "WHERE m.memory_id=%s AND (m.project_id,m.repository,"
                "m.actor)=(%s,%s,%s) FOR UPDATE OF m",
                (mid, *jobs.scope(self.settings)),
            ).fetchone()
            if not row or row["status"] != body.expected_status:
                raise DomainError(
                    "MEMORY_LIFECYCLE_STALE", "Memory is unavailable or version changed"
                )
            if body.operation == "stale":
                conn.execute(
                    "UPDATE knowledge.memory_records SET status='stale',stale_at=now(),"
                    "stale_reason=%s WHERE memory_id=%s",
                    (body.reason, mid),
                )
            else:
                conn.execute(
                    "UPDATE knowledge.memory_records SET status='revoked',revoked_at=now(),"
                    "revoked_reason=%s WHERE memory_id=%s",
                    (body.reason, mid),
                )
            audit(
                conn, row["candidate_id"], body.operation, reviewer=str(owner), reason=body.reason
            )
            return {"memory_id": mid, "status": "stale" if body.operation == "stale" else "revoked"}
