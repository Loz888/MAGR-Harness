"""Rebuildable PostgreSQL memory indexes. Inference runs outside transactions."""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from mgar_v3.domain import DomainError, digest
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory.query_planner import plan_query
from mgar_v3.memory.write import contains_memory_secret
from mgar_v3.rag.text import terms
from mgar_v3.settings import Settings

if TYPE_CHECKING:
    from mgar_v3.coordination.engine import Engine

Row = dict[str, Any]
Conn = psycopg.Connection[Row]
INITIAL_BGE_CONFIG = {
    "projection": "full-cas-fields-v1",
    "chunks": "paragraph-400-codepoints-v1",
    "terms": "jieba-hmm-off-plus-identifiers-v1",
    "bm25": [1.2, 0.75],
    "query_terms": "distinct",
    "rrf": 60,
    "candidate_k": 100,
    "aggregate": "max",
}
# The first BGE generation accepted only already-bounded nonblank slices. Keep
# that exact strategy for those immutable generations and their incremental jobs.
INITIAL_BGE_CONFIG_HASH = digest(INITIAL_BGE_CONFIG)
CONFIG = {
    **INITIAL_BGE_CONFIG,
    "chunks": "paragraph-400-codepoints-preserve-whitespace-token-halves-v2",
}
CONFIG_HASH = digest(CONFIG)


def _error(code: str, status: int = 409) -> DomainError:
    return DomainError(code, code.replace("_", " ").lower(), status)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _object(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _vector(values: Sequence[float]) -> str:
    if (
        not isinstance(values, Sequence)
        or len(values) != 1024
        or not all(type(v) in (int, float) and math.isfinite(v) for v in values)
        or not math.isclose(math.hypot(*values), 1.0, abs_tol=1e-5)
    ):
        raise _error("MEMORY_VECTOR_INVALID")
    return "[" + ",".join(map(str, values)) + "]"


def _chunks(text: str, recover_slices: bool) -> list[tuple[int, str]]:
    # Every character occurs in exactly one slice, including whitespace at a split.
    starts = [0]
    pos = 0
    has_content = False
    while pos < len(text):
        end = min(len(text), pos + 400)
        if end < len(text):
            boundary = text.rfind("\n", pos + 180, end)
            if boundary != -1:
                end = boundary + 1
        if not recover_slices or text[pos:end].strip():
            if has_content:
                starts.append(pos)
            has_content = True
        pos = end
    return [(i, text[i:j]) for i, j in zip(starts, [*starts[1:], len(text)], strict=True)]


class IndexService:
    def __init__(
        self,
        settings: Settings,
        encoder: Any = None,
        *,
        engine: Engine | None = None,
        reranker: Any = None,
    ):
        self.settings = settings
        from mgar_v3.rag.bge import LOCK as embedding_lock
        from mgar_v3.rag.bge import BGEClient

        if encoder is None:
            encoder = BGEClient(settings)

        if type(encoder) is not BGEClient and (
            getattr(encoder, "model_id", None) == "BAAI/bge-m3"
            or encoder.signature == hashlib.sha256(embedding_lock.read_bytes()).hexdigest()
        ):
            raise _error("MEMORY_PROVIDER_MISMATCH")
        self.engine = engine
        self.reranker = reranker
        self.encoder = encoder
        self.cas = ArtifactStore(settings.artifact_root)

    @property
    def namespace(self) -> list[str]:
        return [
            "engineering",
            self.settings.project_id,
            self.settings.repository.lower(),
            self.settings.local_actor,
        ]

    def connect(self) -> Conn:
        return psycopg.connect(self.settings.database_url.get_secret_value(), row_factory=dict_row)

    def write(self) -> Any:
        if self.engine is None or self.engine.settings.database_url != self.settings.database_url:
            raise _error("MEMORY_ENGINE_REQUIRED", 409)
        return self.engine.transaction()

    def _scope(self, namespace: list[str]) -> None:
        engineering = (
            len(namespace) == 4
            and namespace[0] == "engineering"
            and namespace[-1] in self.settings.allowed_actors
        )
        personal = len(namespace) == 3 and namespace[0] == "personal"
        if not (engineering or personal) or namespace[1] != self.settings.project_id:
            raise _error("MEMORY_SCOPE_DENIED", 403)

    def create(self, namespace: list[str] | None = None) -> UUID:
        ns = namespace or self.namespace
        self._scope(ns)
        with self.write() as c:
            c.execute(
                "INSERT INTO knowledge.memory_namespace_revisions(namespace) VALUES(%s) "
                "ON CONFLICT DO NOTHING",
                (Jsonb(ns),),
            )
            counter = c.execute(
                "SELECT * FROM knowledge.memory_namespace_revisions WHERE namespace=%s FOR UPDATE",
                (Jsonb(ns),),
            ).fetchone()
            assert counter
            existing = c.execute(
                "SELECT * FROM knowledge.memory_index_generations "
                "WHERE namespace=%s AND state='building'",
                (Jsonb(ns),),
            ).fetchone()
            if existing:
                self._signature(existing)
                return UUID(str(existing["generation_id"]))
            gen = uuid4()
            c.execute(
                "INSERT INTO knowledge.memory_index_generations "
                "(generation_id,namespace,signature,config_hash,state,base_revision,"
                "indexed_revision,expected_pointer,scanned_revision) VALUES (%s,%s,%s,%s,"
                "'building',%s,%s,%s,%s)",
                (
                    gen,
                    Jsonb(ns),
                    self.encoder.signature,
                    CONFIG_HASH,
                    counter["revision"],
                    counter["revision"],
                    counter["pointer_version"],
                    counter["revision"],
                ),
            )
            c.execute(
                "INSERT INTO knowledge.memory_index_inputs "
                "SELECT %s,memory_id,version FROM knowledge.memory_index_sources "
                "WHERE namespace=%s",
                (gen, Jsonb(ns)),
            )
            return gen

    def _signature(self, gen: Row) -> None:
        if gen["signature"] != self.encoder.signature or gen["config_hash"] not in {
            CONFIG_HASH,
            INITIAL_BGE_CONFIG_HASH,
        }:
            raise _error("MEMORY_INDEX_SIGNATURE_MISMATCH")

    def _generation(
        self, c: Conn, generation: UUID, *, lock: bool = False, check_signature: bool = True
    ) -> Row:
        gen = c.execute(
            "SELECT * FROM knowledge.memory_index_generations WHERE generation_id=%s"
            + (" FOR UPDATE" if lock else ""),
            (generation,),
        ).fetchone()
        if gen is None:
            raise _error("MEMORY_GENERATION_UNKNOWN", 404)
        self._scope(gen["namespace"])
        if check_signature:
            self._signature(gen)
        return gen

    @staticmethod
    def _source(c: Conn, ns: list[str], key: UUID) -> Row | None:
        return c.execute(
            "SELECT * FROM knowledge.memory_index_sources WHERE namespace=%s AND memory_id=%s",
            (Jsonb(ns), key),
        ).fetchone()

    def _fields(self, c: Conn, source: Row) -> tuple[list[str], list[str]]:
        key = source["memory_id"]
        row = self._all_fields(c, source["namespace"], [key]).get(key)
        if row is None:
            raise _error("MEMORY_SOURCE_MISSING")
        return row

    @staticmethod
    def _all_fields(
        c: Conn, ns: list[str], keys: list[UUID]
    ) -> dict[UUID, tuple[list[str], list[str]]]:
        if ns[0] == "personal":
            rows = c.execute(
                "SELECT i.memory_id,i.subject,v.content FROM app.personal_memory_items i JOIN "
                "app.personal_memory_versions v USING(memory_id) WHERE i.memory_id=ANY(%s) "
                "AND v.version=i.current_version AND i.tenant_id=%s AND i.user_id=%s",
                (keys, ns[1], ns[2]),
            ).fetchall()
            return {r["memory_id"]: ([r["subject"], r["content"]], []) for r in rows}
        rows = c.execute(
            "SELECT ids.id AS memory_id,m.subject_key,coalesce(m.summary_hash,l.summary_hash) "
            "summary_hash,"
            "s.subject,s.predicate,s.object_value,e.event_kind,p.task_key,p.recipe_hash,"
            "coalesce(v.payload,review.payload) AS payload,"
            "ARRAY(SELECT z.source_uri FROM app.evidence z JOIN app.runs rr USING(run_id) "
            "JOIN app.tickets tk USING(ticket_id) JOIN app.threads th USING(thread_id) "
            "JOIN app.mandates md USING(mandate_id) WHERE (z.project_id,th.project_id,"
            "th.repository,md.actor)=(%s,%s,%s,%s) AND z.evidence_id IN (SELECT "
            "jsonb_array_elements_text(coalesce(m.evidence_ids,l.evidence_ids))::uuid) ORDER BY "
            "z.source_uri) uris "
            "FROM unnest(%s::uuid[]) ids(id) LEFT JOIN knowledge.memory_records m ON "
            "m.memory_id=ids.id AND (m.project_id,m.repository,m.actor)=(%s,%s,%s) "
            "LEFT JOIN knowledge.memories l ON l.memory_id=ids.id "
            "AND (l.project_id,l.repository,l.actor)=(%s,%s,%s) "
            "LEFT JOIN knowledge.memory_semantic s ON s.memory_id=m.memory_id LEFT JOIN "
            "knowledge.memory_episodic e ON e.memory_id=m.memory_id LEFT JOIN "
            "knowledge.memory_procedural p "
            "ON p.memory_id=m.memory_id LEFT JOIN knowledge.memory_payloads_v2 v ON "
            "v.memory_id=m.memory_id "
            "LEFT JOIN knowledge.review_candidates review ON review.formal_id=m.memory_id "
            "AND review.status='accepted' WHERE m.memory_id IS NOT NULL OR l.memory_id IS NOT NULL",
            (ns[1], *ns[1:], keys, *ns[1:], *ns[1:]),
        ).fetchall()
        result = {}
        for r in rows:
            fields = [
                r[k]
                for k in (
                    "subject_key",
                    "subject",
                    "predicate",
                    "object_value",
                    "event_kind",
                    "task_key",
                )
                if r[k]
            ]
            if r["payload"]:
                fields.append(_object(r["payload"]))
            fields.extend(r["uris"])
            result[r["memory_id"]] = (
                fields,
                [r[k] for k in ("summary_hash", "recipe_hash") if r[k]],
            )
        return result

    def _projection(self, fields: list[str], hashes: list[str]) -> tuple[str, str]:
        bodies = [self.cas.read(h).decode("utf-8") for h in hashes]
        projection = "\n".join([*fields, *bodies])
        if not projection.strip() or contains_memory_secret(projection):
            raise _error("MEMORY_PROJECTION_REJECTED")
        return digest(hashes or fields), projection

    def _prepare(self, fields: list[str], hashes: list[str], *, config_hash: str) -> Row:
        raw_hash, projection = self._projection(fields, hashes)
        recover_slices = config_hash == CONFIG_HASH
        slices = _chunks(projection, recover_slices)
        chunks = []
        for start in range(0, len(slices), 4):
            part = slices[start : start + 4]
            for (offset, body), vec, count in self._encode_passages(part, recover_slices):
                if count > 1024:
                    raise _error("MEMORY_DOCUMENT_TOO_LONG")
                freq = Counter(terms(body))
                chunks.append(
                    (offset, body, _hash(body), sum(freq.values()), count, _vector(vec), freq)
                )
        return {
            "raw_hash": raw_hash,
            "projection_hash": _hash(projection),
            "chunks": chunks,
        }

    def _encode_passages(
        self, part: list[tuple[int, str]], recover_slices: bool
    ) -> Iterator[tuple[tuple[int, str], list[float], int]]:
        try:
            batch = self.encoder.encode_documents([body for _, body in part])
        except DomainError as exc:
            if exc.code != "PASSAGE_TOO_LONG" or not recover_slices:
                raise
            # Unicode normalization can expand one codepoint into many model tokens.
            # Keep full source slices; only the locked tokenizer decides whether they fit.
            if len(part) > 1:
                middle = len(part) // 2
                yield from self._encode_passages(part[:middle], recover_slices)
                yield from self._encode_passages(part[middle:], recover_slices)
                return
            offset, body = part[0]
            first = len(body) - len(body.lstrip())
            end = len(body.rstrip())
            if end - first < 2:
                raise
            middle = (first + end) // 2
            yield from self._encode_passages([(offset, body[:middle])], recover_slices)
            yield from self._encode_passages([(offset + middle, body[middle:])], recover_slices)
            return
        self._batch(batch, len(part))
        yield from zip(part, batch.vectors, batch.token_counts, strict=True)

    def _batch(self, batch: Any, n: int) -> None:
        if (
            batch.signature != self.encoder.signature
            or batch.truncated
            or len(batch.vectors) != n
            or len(batch.token_counts) != n
            or any(type(t) is not int or t <= 0 for t in batch.token_counts)
        ):
            raise _error("MEMORY_ENCODER_MISMATCH")

    def step(self, generation: UUID, *, retry_before: datetime | None = None) -> bool:
        if self.engine is None:
            raise _error("MEMORY_ENGINE_REQUIRED")
        with self.connect() as c:
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            gen = self._generation(c, generation)
            if gen["state"] not in ("active", "building"):
                return False
            ns = gen["namespace"]
            # Unseen base rows and fresh dirty revisions get their first attempt before
            # retries. Persist failed items independently of the dense contiguous prefix.
            item = c.execute(
                "SELECT i.memory_id,0::bigint revision FROM knowledge.memory_index_inputs i "
                "WHERE i.generation_id=%s AND NOT EXISTS (SELECT 1 FROM "
                "knowledge.memory_index_retries r WHERE r.generation_id=i.generation_id "
                "AND r.memory_id=i.memory_id AND r.revision=0) ORDER BY i.memory_id LIMIT 1",
                (generation,),
            ).fetchone()
            if item is None:
                item = c.execute(
                    "SELECT memory_id,revision FROM knowledge.memory_index_changes WHERE "
                    "namespace=%s AND revision=%s",
                    (Jsonb(ns), gen["scanned_revision"] + 1),
                ).fetchone()
            retry = False
            if item is None:
                item = c.execute(
                    "SELECT memory_id,revision FROM knowledge.memory_index_retries WHERE "
                    "generation_id=%s AND retry_at<=least(now(),coalesce(%s,now())) "
                    "ORDER BY retry_at,revision,memory_id LIMIT 1",
                    (generation, retry_before),
                ).fetchone()
                retry = item is not None
            if item is None:
                return False
            rev = item["revision"]
            base = rev == 0
            key = item["memory_id"]
            source = self._source(c, ns, key)
            # Changes after the input snapshot carry their own eventual upsert.
            later = self._changed_after(c, ns, key, gen["base_revision"] if base else rev)
            parts = self._fields(c, source) if source and not later else None
            legacy = bool(
                source
                and ns[0] == "engineering"
                and c.execute(
                    "SELECT 1 FROM knowledge.memories WHERE memory_id=%s AND revoked_at IS NULL",
                    (key,),
                ).fetchone()
            )
        if legacy:
            from mgar_v3.memory.store import MemoryStore

            scoped = self.settings.model_copy(update={"repository": ns[2]})
            with self.write() as c:
                MemoryStore(scoped).import_legacy_in_transaction(c, key, ns[3])
            return True
        error = None
        prepared = None
        if parts:
            try:
                prepared = self._prepare(*parts, config_hash=gen["config_hash"])
            except (DomainError, UnicodeError, OSError, ValueError) as exc:
                error = exc
                # A valid source can still serve genuine BM25 when dense encoding fails.
                # An unreadable or unsafe source cannot publish either representation.
                try:
                    raw, text = self._projection(*parts)
                except (DomainError, UnicodeError, OSError, ValueError):
                    pass
                else:
                    lexical = []
                    for offset, body in _chunks(text, gen["config_hash"] == CONFIG_HASH):
                        freq = Counter(terms(body))
                        lexical.append(
                            (offset, body, _hash(body), sum(freq.values()), None, None, freq)
                        )
                    prepared = {"raw_hash": raw, "projection_hash": _hash(text), "chunks": lexical}
        with self.write() as c:
            current = self._generation(c, generation, lock=True)
            if current["state"] not in ("active", "building"):
                return False
            if (
                base
                and not c.execute(
                    "SELECT 1 FROM knowledge.memory_index_inputs WHERE generation_id=%s AND "
                    "memory_id=%s",
                    (generation, key),
                ).fetchone()
            ):
                return True
            if (
                retry
                and not c.execute(
                    "SELECT 1 FROM knowledge.memory_index_retries WHERE generation_id=%s AND "
                    "revision=%s AND memory_id=%s AND retry_at<=now()",
                    (generation, rev, key),
                ).fetchone()
            ):
                return True
            if not base and not retry and current["scanned_revision"] + 1 != rev:
                return True
            newer = self._changed_after(c, ns, key, gen["base_revision"] if base else rev)
            valid = self._source(c, ns, key)
            if newer or valid != source:
                error = None
            if not newer and valid == source:
                c.execute(
                    "DELETE FROM knowledge.memory_search_documents WHERE generation_id=%s "
                    "AND memory_id=%s",
                    (generation, key),
                )
            if prepared and source and valid == source and not newer:
                chunks = prepared["chunks"]
                c.execute(
                    "INSERT INTO knowledge.memory_search_documents VALUES (%s,%s,%s,%s,%s,%s)",
                    (
                        generation,
                        key,
                        source["version"],
                        prepared["raw_hash"],
                        prepared["projection_hash"],
                        [p[2] for p in chunks],
                    ),
                )
                with c.cursor() as cursor:
                    cursor.executemany(
                        "INSERT INTO knowledge.memory_search_chunks VALUES "
                        "(%s,%s,%s,%s,%s,%s,%s,%s,%s::vector)",
                        [(generation, key, n, *p[:6]) for n, p in enumerate(chunks)],
                    )
                    cursor.executemany(
                        "INSERT INTO knowledge.memory_term_postings VALUES (%s,%s,%s,%s,%s)",
                        [
                            (generation, key, n, term, tf)
                            for n, p in enumerate(chunks)
                            for term, tf in p[-1].items()
                        ],
                    )
            if error is not None:
                reason = error.code if isinstance(error, DomainError) else type(error).__name__
                c.execute(
                    "INSERT INTO knowledge.memory_index_retries VALUES"
                    "(%s,%s,%s,%s,1,%s,clock_timestamp()+interval '30 seconds') ON CONFLICT "
                    "(generation_id,revision,memory_id) DO UPDATE SET attempts="
                    "knowledge.memory_index_retries.attempts+1,reason=excluded.reason,"
                    "lexical_ready=excluded.lexical_ready,retry_at=excluded.retry_at",
                    (generation, rev, key, reason, prepared is not None),
                )
            else:
                c.execute(
                    "DELETE FROM knowledge.memory_index_retries WHERE generation_id=%s "
                    "AND revision=%s AND memory_id=%s",
                    (generation, rev, key),
                )
                if base:
                    c.execute(
                        "DELETE FROM knowledge.memory_index_inputs WHERE generation_id=%s "
                        "AND memory_id=%s",
                        (generation, key),
                    )
            scanned = max(current["scanned_revision"], rev)
            c.execute(
                "UPDATE knowledge.memory_index_generations SET scanned_revision=%s,"
                "last_serviced=clock_timestamp(),"
                "indexed_revision=coalesce((SELECT min(revision)-1 FROM "
                "knowledge.memory_index_retries WHERE generation_id=%s AND revision>0),%s),"
                "manifest_hash=NULL,verified_revision=NULL,next_attempt=NULL,"
                "error_code=(SELECT reason FROM knowledge.memory_index_retries WHERE "
                "generation_id=%s "
                "ORDER BY revision,memory_id LIMIT 1) WHERE generation_id=%s",
                (scanned, generation, scanned, generation, generation),
            )
        if error is not None:
            raise error
        return True

    @staticmethod
    def _changed_after(c: Conn, ns: list[str], key: UUID, rev: int) -> bool:
        return (
            c.execute(
                "SELECT 1 FROM knowledge.memory_index_changes WHERE namespace=%s "
                "AND memory_id=%s AND revision>%s LIMIT 1",
                (Jsonb(ns), key, rev),
            ).fetchone()
            is not None
        )

    def verify(self, generation: UUID) -> Row:
        # A failed recheck must invalidate earlier permission to switch a building
        # generation. Do this before reading any CAS bytes, in a short transaction.
        with self.write() as c:
            self._generation(c, generation)
            c.execute(
                "UPDATE knowledge.memory_index_generations SET verified_revision=NULL,"
                "manifest_hash=NULL WHERE generation_id=%s AND state='building' "
                "AND verified_revision IS NOT NULL",
                (generation,),
            )
        with self.connect() as c:
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            snapshot = self._generation(c, generation)
            if c.execute(
                "SELECT 1 FROM knowledge.memory_index_inputs WHERE generation_id=%s LIMIT 1",
                (generation,),
            ).fetchone():
                raise _error("MEMORY_INDEX_NOT_READY")
            parents = c.execute(
                "SELECT * FROM knowledge.memory_index_sources WHERE namespace=%s",
                (Jsonb(snapshot["namespace"]),),
            ).fetchall()
            source_parts = self._all_fields(
                c, snapshot["namespace"], [p["memory_id"] for p in parents]
            )
        # Reconstruct each expected text from authoritative fields and verified CAS,
        # independently of the indexed packet, outside the transaction and row locks.
        expected_hashes = {}
        for key, parts in source_parts.items():
            raw_hash, projection = self._projection(*parts)
            expected_hashes[key] = (raw_hash, _hash(projection))
        with self.write() as c:
            gen = self._generation(c, generation, lock=True)
            if gen["indexed_revision"] != snapshot["indexed_revision"]:
                raise _error("MEMORY_INDEX_NOT_READY")
            ns = gen["namespace"]
            counter = c.execute(
                "SELECT revision FROM knowledge.memory_namespace_revisions "
                "WHERE namespace=%s FOR SHARE",
                (Jsonb(ns),),
            ).fetchone()
            assert counter
            pending = c.execute(
                "SELECT count(*) n FROM knowledge.memory_index_inputs WHERE generation_id=%s",
                (generation,),
            ).fetchone()
            assert pending
            if pending["n"] or gen["indexed_revision"] != counter["revision"]:
                raise _error("MEMORY_INDEX_NOT_READY")
            mismatch = c.execute(
                "WITH expected AS (SELECT memory_id,version FROM knowledge.memory_index_sources "
                "WHERE namespace=%s), actual AS (SELECT memory_id,version FROM "
                "knowledge.memory_search_documents WHERE generation_id=%s) "
                "SELECT 1 FROM expected FULL JOIN actual USING(memory_id,version) "
                "WHERE expected.memory_id IS NULL OR actual.memory_id IS NULL LIMIT 1",
                (Jsonb(ns), generation),
            ).fetchone()
            if mismatch:
                raise _error("MEMORY_COVERAGE_MISMATCH")
            docs = c.execute(
                "WITH lengths AS MATERIALIZED (SELECT memory_id,ordinal,sum(tf) AS n "
                "FROM knowledge.memory_term_postings WHERE generation_id=%s "
                "GROUP BY memory_id,ordinal) SELECT d.memory_id,d.version,d.raw_hash,"
                "d.projection_hash,d.chunk_hashes,array_agg(c.content_hash ORDER BY c.ordinal) "
                "AS actual,encode(sha256(convert_to(string_agg(c.body,'' ORDER BY c.ordinal),"
                "'UTF8')),'hex') AS reconstructed,bool_and(c.content_hash=encode(sha256("
                "convert_to(c.body,'UTF8')),'hex') AND c.doc_length=coalesce(lengths.n,0)) ok "
                "FROM knowledge.memory_search_documents d LEFT JOIN "
                "knowledge.memory_search_chunks c "
                "USING(generation_id,memory_id) LEFT JOIN lengths USING(memory_id,ordinal) "
                "WHERE d.generation_id=%s GROUP BY d.generation_id,d.memory_id "
                "ORDER BY d.memory_id",
                (generation, generation),
            ).fetchall()
            if any(
                expected_hashes.get(r["memory_id"]) != (r["raw_hash"], r["projection_hash"])
                for r in docs
            ):
                raise _error("MEMORY_SOURCE_PROJECTION_MISMATCH")
            if any(
                r["actual"] != r["chunk_hashes"]
                or r["reconstructed"] != r["projection_hash"]
                or not r["ok"]
                for r in docs
            ):
                raise _error("MEMORY_CHUNK_MISMATCH")
            manifest = {
                "namespace": ns,
                "signature": gen["signature"],
                "config_hash": gen["config_hash"],
                "generation_id": str(generation),
                "revision": counter["revision"],
                "dimension": 1024,
                "documents": [{**r, "memory_id": str(r["memory_id"])} for r in docs],
            }
            sha = digest(manifest)
            c.execute(
                "UPDATE knowledge.memory_index_generations SET manifest_hash=%s,"
                "verified_revision=indexed_revision WHERE generation_id=%s",
                (sha, generation),
            )
            return {
                **manifest,
                "manifest_hash": sha,
                "eligible": len(docs),
                "chunks": sum(len(r["chunk_hashes"]) for r in docs),
            }

    def activate(self, generation: UUID, expected_active: UUID | None) -> None:
        with self.write() as c:
            gen = self._generation(c, generation, lock=True)
            counter = c.execute(
                "SELECT * FROM knowledge.memory_namespace_revisions WHERE namespace=%s FOR UPDATE",
                (Jsonb(gen["namespace"]),),
            ).fetchone()
            assert counter
            active = c.execute(
                "SELECT generation_id FROM knowledge.memory_index_generations "
                "WHERE namespace=%s AND state='active'",
                (Jsonb(gen["namespace"]),),
            ).fetchone()
            if active and active["generation_id"] == generation:
                return
            if (
                gen["state"] != "building"
                or gen["verified_revision"] != counter["revision"]
                or not gen["manifest_hash"]
                or gen["expected_pointer"] != counter["pointer_version"]
                or (active["generation_id"] if active else None) != expected_active
            ):
                raise _error("MEMORY_ACTIVATION_CONFLICT")
            if active:
                c.execute(
                    "UPDATE knowledge.memory_index_generations SET state='retiring' "
                    "WHERE generation_id=%s",
                    (expected_active,),
                )
            c.execute(
                "UPDATE knowledge.memory_index_generations SET state='active' "
                "WHERE generation_id=%s",
                (generation,),
            )
            c.execute(
                "UPDATE knowledge.memory_namespace_revisions SET pointer_version=pointer_version+1 "
                "WHERE namespace=%s",
                (Jsonb(gen["namespace"]),),
            )

    def cleanup(self, generation: UUID) -> None:
        with self.write() as c:
            gen = self._generation(c, generation, lock=True, check_signature=False)
            if gen["state"] == "retired":
                return
            if gen["state"] != "retiring":
                raise _error("MEMORY_GENERATION_IN_USE")
            c.execute(
                "DELETE FROM knowledge.memory_search_documents WHERE generation_id=%s",
                (generation,),
            )
            c.execute(
                "DELETE FROM knowledge.memory_index_retries WHERE generation_id=%s", (generation,)
            )
            c.execute(
                "DELETE FROM knowledge.memory_index_inputs WHERE generation_id=%s", (generation,)
            )
            c.execute(
                "UPDATE knowledge.memory_index_generations SET state='retired' "
                "WHERE generation_id=%s",
                (generation,),
            )

    def status(self, namespace: list[str] | None = None) -> Row:
        ns = namespace or self.namespace
        self._scope(ns)
        with self.connect() as c:
            row = c.execute(
                "SELECT n.revision source_revision,n.pointer_version,g.generation_id,"
                "g.indexed_revision,g.signature,g.error_code,g.scanned_revision,"
                "(SELECT count(*) FROM knowledge.memory_index_retries r WHERE r.generation_id="
                "coalesce(g.generation_id,b.generation_id)) pending_vectors,b.generation_id "
                "building_generation,"
                "b.base_revision,b.error_code build_error,b.next_attempt build_next_attempt,"
                "(SELECT count(*) FROM knowledge.memory_index_inputs i WHERE "
                "i.generation_id=b.generation_id) pending_inputs,n.revision-coalesce("
                "g.indexed_revision,0) pending_changes FROM knowledge.memory_namespace_revisions n "
                "LEFT JOIN knowledge.memory_index_generations g ON g.namespace=n.namespace AND "
                "g.state='active' LEFT JOIN knowledge.memory_index_generations b ON "
                "b.namespace=n.namespace AND b.state='building' WHERE n.namespace=%s",
                (Jsonb(ns),),
            ).fetchone()
        return row or {"source_revision": 0, "generation_id": None, "indexed_revision": None}

    def run_once(self) -> bool:
        with self.write() as c:
            c.execute(
                "WITH expired AS (SELECT i.memory_id,v.version FROM app.personal_memory_items i "
                "JOIN app.personal_memory_versions v ON v.memory_id=i.memory_id AND "
                "v.version=i.current_version WHERE i.tenant_id=%s AND v.status='active' "
                "AND v.valid_until<=now() AND NOT EXISTS (SELECT 1 FROM "
                "knowledge.personal_memory_index_expirations x WHERE "
                "(x.memory_id,x.version)=(i.memory_id,v.version)) ORDER BY v.valid_until LIMIT 64),"
                "receipts AS (INSERT INTO knowledge.personal_memory_index_expirations "
                "SELECT * FROM expired ON CONFLICT DO NOTHING RETURNING memory_id) "
                "SELECT knowledge.memory_changed(jsonb_build_array('personal',i.tenant_id,"
                "i.user_id),i.memory_id) FROM receipts JOIN app.personal_memory_items i "
                "USING(memory_id) ORDER BY i.user_id,i.memory_id",
                (self.settings.project_id,),
            )
            row = c.execute(
                "SELECT n.namespace,n.historical,n.pointer_version,g.generation_id,g.state FROM "
                "knowledge.memory_namespace_revisions n LEFT JOIN "
                "knowledge.memory_index_generations g "
                "ON g.namespace=n.namespace AND g.state IN ('active','building') "
                "WHERE n.namespace->>1=%s AND (n.namespace->>0='personal' OR "
                "n.namespace->>-1=ANY(%s)) "
                "AND (g.next_attempt IS NULL OR g.next_attempt<=now()) "
                "AND ((g.generation_id IS NULL AND NOT n.historical) OR "
                "g.scanned_revision<n.revision OR EXISTS(SELECT 1 FROM "
                "knowledge.memory_index_inputs i WHERE i.generation_id=g.generation_id AND NOT "
                "EXISTS(SELECT 1 FROM knowledge.memory_index_retries r WHERE r.generation_id="
                "i.generation_id AND r.memory_id=i.memory_id AND r.revision=0)) OR EXISTS(SELECT 1 "
                "FROM knowledge.memory_index_retries r WHERE r.generation_id=g.generation_id AND "
                "r.retry_at<=now()) OR (g.state='building' AND NOT n.historical AND "
                "n.pointer_version=0 "
                "AND NOT EXISTS(SELECT 1 FROM knowledge.memory_index_retries r WHERE "
                "r.generation_id="
                "g.generation_id))) ORDER BY g.last_serviced NULLS FIRST,n.namespace LIMIT 1",
                (self.settings.project_id, self.settings.allowed_actors),
            ).fetchone()
        if not row:
            return False
        gen = row["generation_id"] or self.create(row["namespace"])
        try:
            if self.step(gen):
                return True
            if not row["historical"] and row["pointer_version"] == 0:
                self.verify(gen)
                self.activate(gen, None)
                return True
        except (DomainError, OSError, UnicodeError, ValueError) as exc:
            code = exc.code if isinstance(exc, DomainError) else type(exc).__name__
            with self.write() as c:
                # Item-specific failures already have durable retry rows. Do not
                # put the entire generation (or subsequent namespaces) to sleep.
                if c.execute(
                    "SELECT 1 FROM knowledge.memory_index_retries WHERE generation_id=%s "
                    "AND reason=%s LIMIT 1",
                    (gen, code),
                ).fetchone():
                    return True
                c.execute(
                    "UPDATE knowledge.memory_index_generations SET error_code=%s,"
                    "next_attempt=now()+interval '30 seconds' WHERE generation_id=%s",
                    (code, gen),
                )
            raise
        return False

    def sync(self, limit: int, *, rebuild: bool = False, generation: UUID | None = None) -> Row:
        if not 1 <= limit <= 128:
            raise _error("MEMORY_BATCH_INVALID", 422)
        state = self.status()
        gen = (
            state.get("building_generation")
            or (None if rebuild else state["generation_id"])
            or (generation if generation is not None else self.create())
        )
        if generation is not None:
            if generation not in {state.get("building_generation"), state["generation_id"]}:
                raise _error("MEMORY_GENERATION_UNKNOWN", 404)
            gen = generation
        errors = []
        count = 0
        for _ in range(limit):
            try:
                if not self.step(gen):
                    break
            except (DomainError, OSError, UnicodeError, ValueError) as exc:
                code = exc.code if isinstance(exc, DomainError) else type(exc).__name__
                with self.connect() as c:
                    if not c.execute(
                        "SELECT 1 FROM knowledge.memory_index_retries WHERE "
                        "generation_id=%s AND reason=%s LIMIT 1",
                        (gen, code),
                    ).fetchone():
                        raise
                errors.append(code)
            count += 1
        with self.connect() as c:
            row = c.execute(
                "SELECT g.state,g.scanned_revision,g.indexed_revision,n.revision,"
                "(SELECT count(*) FROM knowledge.memory_index_retries WHERE "
                "generation_id=g.generation_id) "
                "pending_vectors,(SELECT count(*) FROM knowledge.memory_index_inputs WHERE "
                "generation_id=g.generation_id) pending_inputs FROM "
                "knowledge.memory_index_generations g "
                "JOIN knowledge.memory_namespace_revisions n USING(namespace) WHERE "
                "g.generation_id=%s",
                (gen,),
            ).fetchone()
        assert row
        if row["state"] not in {"building", "active"}:
            raise _error("MEMORY_ACTIVATION_CONFLICT")
        finished = (
            not row["pending_inputs"]
            and not row["pending_vectors"]
            and row["indexed_revision"] == row["revision"]
        )
        if finished and row["state"] == "building":
            self.verify(gen)
            self.activate(gen, state["generation_id"])
            row["state"] = "active"
        return {
            "generation_id": str(gen),
            "processed": count,
            "failures": errors,
            "status": "failed"
            if errors or (row["pending_vectors"] and not count)
            else "ready"
            if finished
            else "more",
            "cursor": {"generation_id": str(gen), **row},
        }

    def wait(self, revision: int, timeout: float, namespace: list[str] | None = None) -> Row:
        if revision < 0 or not 0 <= timeout <= 300:
            raise _error("MEMORY_WAIT_INVALID", 422)
        end = time.monotonic() + timeout
        while True:
            status = self.status(namespace)
            if status["generation_id"] and status["indexed_revision"] >= revision:
                return status
            if time.monotonic() >= end:
                raise _error("MEMORY_INDEX_NOT_READY", 503)
            time.sleep(min(0.1, max(0, end - time.monotonic())))

    def search_engineering(
        self,
        query: str,
        top_k: int | None = None,
        *,
        kinds: Sequence[str] | None = None,
        scope: str | None = None,
        commit: str | None = None,
        structured: bool = False,
        current_only: bool = True,
        wait_through_revision: int | None = None,
        timeout_seconds: float = 5,
        evaluation_generation: UUID | None = None,
        mode: str | None = None,
        dense_path: str = "ann",
        actor: str | None = None,
        execution_mode: str = "fixture",
        include_unknown: bool = False,
        candidate_k: int | None = None,
        context_tokens: int | None = None,
    ) -> Row:
        ns = self.namespace
        ns[-1] = actor or self.settings.local_actor
        self._scope(ns)
        if execution_mode not in {"fixture", "live", "host"} or (
            include_unknown and not self.settings.memory_allow_unknown_sources
        ):
            raise _error("MEMORY_SOURCE_MODE_DENIED", 403)
        if wait_through_revision is not None:
            self.wait(wait_through_revision, timeout_seconds, ns)
        plan = plan_query(
            self.settings,
            query,
            top_k=top_k,
            candidate_k=candidate_k,
            kinds=kinds,
            context_tokens=context_tokens,
            structured=structured,
        )
        conditions = ["s.source_mode=ANY(%s)", "s.kind=ANY(%s)"]
        args: list[Any] = [
            [execution_mode, "unknown"] if include_unknown else [execution_mode],
            plan.kinds,
        ]
        if scope:
            conditions.append("s.scope_kind=%s")
            args.append(scope)
        if scope == "commit" or structured or current_only:
            conditions.append("(s.scope_kind<>'commit' OR s.commit_sha=%s)")
            args.append(commit)
        requested = "structured" if structured else mode or self.settings.memory_retrieval_mode
        result = self._search(
            ns,
            plan.query,
            plan.top_k,
            conditions,
            args,
            evaluation_generation,
            requested,
            dense_path,
            plan.candidate_k,
        )
        result["planner"] = plan.trace()
        return result

    def search_personal(
        self,
        tenant: str,
        user: UUID,
        project: str | None,
        source_project: str | None,
        include_personal: bool,
        query: str,
        top_k: int,
        kinds: Sequence[str] | None = None,
    ) -> Row:
        ns = ["personal", tenant, str(user)]
        self._scope(ns)
        # Evaluate membership and expiration in the same snapshot as both ranking arms.
        conditions = [
            "(s.project_filter IS NOT DISTINCT FROM %s OR (%s AND s.project_filter IS NULL) "
            "OR (s.project_filter=%s AND s.recall_policy='explicit_projects'))",
            "(s.valid_until IS NULL OR s.valid_until>now())",
            "EXISTS(SELECT 1 FROM app.web_accounts a WHERE a.user_id=%s AND "
            "(s.project_filter IS NULL OR (a.is_owner AND EXISTS (SELECT 1 FROM "
            "app.harness_managed_projects p WHERE p.workspace_id=s.project_filter)) OR EXISTS "
            "(SELECT 1 FROM app.harness_project_memberships m WHERE m.user_id=a.user_id AND "
            "m.workspace_id=s.project_filter AND m.revoked_at IS NULL)))",
        ]
        args: list[Any] = [project, include_personal, source_project, user]
        if kinds:
            conditions.append("s.kind=ANY(%s)")
            args.append(list(kinds))
        return self._search(ns, query, top_k, conditions, args, None, "hybrid", "auto")

    def _search(
        self,
        ns: list[str],
        query: str,
        top_k: int,
        conditions: list[str],
        args: list[Any],
        requested: UUID | None,
        mode: str,
        dense_path: str,
        candidate_k: int = 100,
    ) -> Row:
        if (
            not 1 <= top_k <= 100
            or mode not in {"bm25", "dense", "hybrid", "hybrid_rerank", "structured"}
            or dense_path not in {"auto", "ann", "exact"}
            or not top_k <= candidate_k <= 512
        ):
            raise _error("MEMORY_QUERY_INVALID", 422)
        vec, degraded = None, None
        actual = "hybrid" if mode == "hybrid_rerank" else mode
        if actual in {"hybrid", "dense"}:
            try:
                batch = self.encoder.encode_queries([query])
                self._batch(batch, 1)
                vec = _vector(batch.vectors[0])
            except (DomainError, OSError, ValueError) as exc:
                degraded = exc.code if isinstance(exc, DomainError) else type(exc).__name__
                actual = "bm25"
        for attempt in range(3):
            try:
                result = self._rank_snapshot(
                    ns,
                    query,
                    candidate_k if mode == "hybrid_rerank" else top_k,
                    conditions,
                    args,
                    requested,
                    actual,
                    dense_path,
                    vec,
                    degraded,
                    candidate_k,
                )
                break
            except (psycopg.errors.SerializationFailure, psycopg.errors.DeadlockDetected) as exc:
                if attempt == 2:
                    raise _error("MEMORY_INDEX_BUSY", 503) from exc
            except DomainError as exc:
                if requested or exc.code != "MEMORY_INDEX_NOT_READY":
                    raise
                source_revision = self.status(ns).get("source_revision", 0)
                return {
                    "requested_mode": mode,
                    "actual_mode": "unavailable",
                    "mode": "unavailable",
                    "retrieval_mode": "unavailable",
                    "degraded_reason": exc.code,
                    "hits": [],
                    "generation_id": None,
                    "pending_changes": source_revision,
                    "source_revision": source_revision,
                    "indexed_revision": None,
                    "freshness": "unavailable",
                    "dense_chunk_ids": [],
                    "query_embedding_count": int(vec is not None),
                    "document_embeddings_computed_online": 0,
                    "embedding_signature": None,
                }
        if mode == "hybrid_rerank" and result["actual_mode"] == "hybrid":
            try:
                from mgar_v3.rag.cross_encoder import CrossEncoderReranker

                if self.reranker is None:
                    self.reranker = CrossEncoderReranker(self.settings)
                if type(self.reranker) is not CrossEncoderReranker and (
                    self.reranker.model_id == CrossEncoderReranker.model_id
                    or self.reranker.signature == CrossEncoderReranker.signature
                ):
                    raise _error("MEMORY_RERANKER_IDENTITY_MISMATCH")
                hits = result["hits"]
                scores = []
                result["reranker_calls"] = 0
                result["reranker_candidate_count"] = len(hits)
                for start in range(0, len(hits), 64):
                    passages = [h["snippet"] for h in hits[start : start + 64]]
                    result["reranker_calls"] += 1
                    scores.extend(self.reranker.rerank(query, passages))
                if not hits:
                    raise _error("NO_RERANK_CANDIDATES")
                if len(scores) != len(hits) or not all(
                    type(s) in (int, float) and math.isfinite(s) for s in scores
                ):
                    raise _error("MEMORY_RERANK_OUTPUT_INVALID", 503)
                for hit, score in zip(hits, scores, strict=True):
                    hit["reranker_score"] = score
                threshold = (
                    self.settings.memory_reranker_min_logit
                    if type(self.reranker) is CrossEncoderReranker
                    and self.reranker.signature == CrossEncoderReranker.signature
                    else None
                )
                kept = [h for h in hits if threshold is None or h["reranker_score"] >= threshold]
                ranked = sorted(
                    kept, key=lambda h: (-h["reranker_score"], -h["rrf_score"], h["memory_id"])
                )
                result["hits"] = ranked
                result.update(
                    actual_mode="hybrid_rerank",
                    mode="hybrid_rerank",
                    reranker_signature=self.reranker.signature,
                    reranker_model=self.reranker.model_id,
                    reranker_revision=self.reranker.revision,
                    reranker_min_logit=threshold,
                    reranker_rejected=len(hits) - len(kept),
                )
            except (DomainError, OSError, ValueError) as exc:
                result["degraded_reason"] = (
                    exc.code if isinstance(exc, DomainError) else type(exc).__name__
                )
            # Re-check the same generation, live ACL, version, source mode and content
            # after the cross-encoder returns. Never hold a PG transaction during inference.
            keys = [h["memory_id"] for h in result["hits"]]
            with self.connect() as c:
                # Apply the bounded candidate IDs inside the source view as well:
                # PG does not push a chunk-side ANY predicate across every UNION arm.
                valid = c.execute(
                    "SELECT c.memory_id,c.ordinal,c.content_hash FROM "
                    "knowledge.memory_search_chunks c JOIN knowledge.memory_index_generations g "
                    "USING(generation_id) JOIN knowledge.memory_search_documents d "
                    "USING(generation_id,memory_id) JOIN (SELECT s.memory_id,s.namespace,s.version "
                    "FROM knowledge.memory_index_sources s WHERE s.memory_id=ANY(%s) AND "
                    "s.namespace=%s"
                    + "".join(" AND " + cond for cond in conditions)
                    + " OFFSET 0) permitted ON permitted.memory_id=c.memory_id AND "
                    "permitted.version=d.version AND permitted.namespace=g.namespace "
                    "WHERE c.generation_id=%s AND c.memory_id=ANY(%s) AND g.state=ANY(%s)",
                    (
                        keys,
                        Jsonb(ns),
                        *args,
                        result["generation_id"],
                        keys,
                        ["active", "building"] if requested else ["active"],
                    ),
                ).fetchall()
            permitted = {(h["memory_id"], h["ordinal"], h["content_hash"]) for h in valid}
            result["hits"] = [
                h
                for h in result["hits"]
                if (h["memory_id"], h["ordinal"], h["content_hash"]) in permitted
            ]
        for h in result["hits"]:
            h["score"] = (
                h.get("reranker_score")
                if result["actual_mode"] == "hybrid_rerank"
                else (
                    h["lexical_score"]
                    if result["actual_mode"] == "bm25"
                    else h["dense_score"]
                    if result["actual_mode"] == "dense"
                    else h["rrf_score"]
                )
            )
        result["retrieval_policy_hash"] = digest(
            [
                mode,
                candidate_k,
                top_k,
                60,
                1.2,
                0.75,
                result.get("reranker_signature"),
                result.get("reranker_min_logit"),
            ]
        )
        result["hits"] = result["hits"][:top_k]
        result.update(
            requested_mode=mode, retrieval_mode=result["actual_mode"], candidate_k=candidate_k
        )
        return result

    def _rank_snapshot(
        self,
        ns: list[str],
        query: str,
        top_k: int,
        conditions: list[str],
        args: list[Any],
        requested: UUID | None,
        mode: str,
        dense_path: str,
        vec: str | None,
        degraded: str | None,
        candidate_k: int,
    ) -> Row:
        with self.connect() as c:
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            # Bind after query encoding. A concurrent switch can only select the new whole
            # generation; a shared row lock drains all readers before retirement/cleanup.
            gen = c.execute(
                "SELECT g.*,n.revision source_revision FROM knowledge.memory_index_generations g "
                "JOIN knowledge.memory_namespace_revisions n USING(namespace) WHERE namespace=%s "
                "AND "
                + (
                    "generation_id=%s AND state IN ('building','active')"
                    if requested
                    else "(state='active' OR (state='building' AND g.scanned_revision=n.revision "
                    "AND EXISTS(SELECT 1 FROM knowledge.memory_index_retries r WHERE "
                    "r.generation_id=g.generation_id) "
                    "AND NOT EXISTS(SELECT 1 FROM knowledge.memory_index_sources s WHERE "
                    "s.namespace=g.namespace "
                    "AND NOT EXISTS(SELECT 1 FROM knowledge.memory_search_documents d WHERE "
                    "d.generation_id="
                    "g.generation_id AND d.memory_id=s.memory_id AND d.version=s.version)))) "
                    "ORDER BY (state='active') DESC LIMIT 1"
                )
                + " FOR SHARE OF g",
                (Jsonb(ns), requested) if requested else (Jsonb(ns),),
            ).fetchone()
            if gen is None:
                raise _error("MEMORY_INDEX_NOT_READY", 503)
            if gen["config_hash"] not in {CONFIG_HASH, INITIAL_BGE_CONFIG_HASH}:
                raise _error("MEMORY_INDEX_SIGNATURE_MISMATCH")
            encoded = vec is not None
            if gen["signature"] != self.encoder.signature and mode in {"hybrid", "dense"}:
                mode, vec, degraded = "bm25", None, "MEMORY_INDEX_SIGNATURE_MISMATCH"
            if (
                requested
                and c.execute(
                    "SELECT 1 FROM knowledge.memory_index_inputs WHERE generation_id=%s LIMIT 1",
                    (requested,),
                ).fetchone()
            ):
                raise _error("MEMORY_INDEX_NOT_READY", 503)
            generation = gen["generation_id"]
            eligible = (
                "SELECT s.memory_id,s.version,d.projection_hash FROM "
                "knowledge.memory_index_sources s "
                "JOIN knowledge.memory_search_documents d ON d.memory_id=s.memory_id AND "
                "d.version=s.version AND d.generation_id=%s WHERE s.namespace=%s"
                + "".join(" AND " + p for p in conditions)
            )
            params = [generation, Jsonb(ns), *args]
            # An unreadable CAS has no materialized document. Count scoped
            # source retries directly, including those before lexical indexing.
            pending = c.execute(
                "SELECT count(DISTINCT r.memory_id) n,count(DISTINCT r.memory_id) "
                "FILTER(WHERE NOT r.lexical_ready) missing_projection "
                "FROM knowledge.memory_index_retries r JOIN LATERAL (SELECT 1 FROM "
                "knowledge.memory_index_sources s WHERE s.memory_id=r.memory_id AND s.namespace=%s"
                + "".join(" AND " + cond for cond in conditions)
                + " LIMIT 1) permitted ON true WHERE r.generation_id=%s",
                (Jsonb(ns), *args, generation),
            ).fetchone()
            assert pending
            pending_vectors, pending_projections = pending["n"], pending["missing_projection"]
            if pending_vectors and mode in {"hybrid", "dense"}:
                mode, vec = "bm25", None
                degraded = (
                    "DOCUMENT_PROJECTION_PENDING"
                    if pending_projections
                    else "DOCUMENT_EMBEDDINGS_PENDING"
                )
            dense: list[Row]
            if mode == "structured":
                selected = c.execute(
                    eligible + " ORDER BY s.memory_id LIMIT %s", (*params, top_k)
                ).fetchall()
                fused = [
                    {
                        **r,
                        "ordinal": None,
                        "content_hash": r["projection_hash"],
                        "lexical_score": None,
                        "dense_score": None,
                        "lexical_rank": None,
                        "dense_rank": None,
                        "rrf_score": 0.0,
                    }
                    for r in selected
                ]
                lex, dense = [], []
            else:
                lex = (
                    self._bm25(c, eligible, params, generation, query, candidate_k)
                    if mode != "dense"
                    else []
                )
                dense, dense_path = (
                    self._dense(c, eligible, params, generation, vec, dense_path, candidate_k)
                    if vec
                    else ([], "unavailable")
                )
                fused = self._fuse(lex, dense)[:top_k]
                if fused:
                    keys = [h["memory_id"] for h in fused]
                    ordinals = [h["ordinal"] for h in fused]
                    passages = c.execute(
                        "SELECT c.memory_id,c.ordinal,c.body,c.start_char FROM "
                        "unnest(%s::uuid[],%s::int[]) h(memory_id,ordinal) "
                        "JOIN knowledge.memory_search_chunks c USING(memory_id,ordinal) "
                        "WHERE c.generation_id=%s",
                        (keys, ordinals, generation),
                    ).fetchall()
                    by_key = {(r["memory_id"], r["ordinal"]): r for r in passages}
                    for hit in fused:
                        passage = by_key[hit["memory_id"], hit["ordinal"]]
                        body = passage["body"]
                        excerpt = body.lstrip()
                        hit.update(
                            snippet=excerpt[:2048],
                            start_char=passage["start_char"] + len(body) - len(excerpt),
                        )
            if ns[0] == "engineering" and fused:
                records = c.execute(
                    "SELECT m.memory_id,s.source_mode, "
                    "(to_jsonb(m)-'commit_sha'-'scope_kind'-'legacy_memory_id') || "
                    "jsonb_build_object('commit',m.commit_sha,'scope',m.scope_kind,"
                    "'legacy',m.legacy_memory_id IS NOT NULL,'detail',"
                    "coalesce(to_jsonb(ep),to_jsonb(sm),to_jsonb(pr))-'memory_id' || "
                    "jsonb_build_object('kind',m.memory_kind)) AS record,"
                    "ARRAY(SELECT DISTINCT e.source_uri FROM app.evidence e JOIN app.runs r "
                    "USING(run_id) JOIN app.tickets k USING(ticket_id) JOIN app.threads t "
                    "USING(thread_id) JOIN app.mandates a USING(mandate_id) "
                    "WHERE m.evidence_ids ? e.evidence_id::text AND (e.project_id,t.project_id,"
                    "t.repository,a.actor)=(m.project_id,m.project_id,m.repository,m.actor) "
                    "ORDER BY e.source_uri) AS source_uris FROM knowledge.memory_index_sources s "
                    "JOIN knowledge.memory_records m USING(memory_id) "
                    "LEFT JOIN knowledge.memory_episodic ep USING(memory_id) "
                    "LEFT JOIN knowledge.memory_semantic sm USING(memory_id) "
                    "LEFT JOIN knowledge.memory_procedural pr USING(memory_id) WHERE "
                    "s.namespace=%s "
                    "AND s.memory_id=ANY(%s)",
                    (Jsonb(ns), [h["memory_id"] for h in fused]),
                ).fetchall()
                metadata = {r["memory_id"]: r for r in records}
                fused = [
                    {**h, **metadata[h["memory_id"]]} for h in fused if h["memory_id"] in metadata
                ]
            return {
                "generation_id": str(generation),
                "embedding_signature": gen["signature"],
                "encoder_model_id": getattr(self.encoder, "model_id", "fixture"),
                "index_config_hash": gen["config_hash"],
                "source_revision": gen["source_revision"],
                "indexed_revision": gen["indexed_revision"],
                "pending_changes": gen["source_revision"] - gen["indexed_revision"],
                "freshness": "current"
                if gen["source_revision"] == gen["indexed_revision"] and not pending_vectors
                else "lagging",
                "mode": mode,
                "actual_mode": mode,
                "pending_vectors": pending_vectors,
                "pending_projections": pending_projections,
                "degraded_reason": degraded,
                "query_embedding_count": int(encoded),
                "document_embeddings_computed_online": 0,
                "coverage_status": "projection_incomplete"
                if pending_projections
                else "lexical_ready_dense_pending"
                if pending_vectors
                else "complete_at_watermark",
                "dense_path": dense_path,
                "hnsw_ef_search": 200 if dense_path == "ann" else None,
                "hnsw_iterative_scan": "strict_order" if dense_path == "ann" else None,
                "lexical_candidates": len(lex),
                "dense_candidates": len(dense),
                "hits": fused,
                "dense_chunk_ids": [(str(r["memory_id"]), r["ordinal"]) for r in dense],
            }

    @staticmethod
    def _bm25(
        c: Conn, eligible: str, params: list[Any], gen: UUID, query: str, candidate_k: int = 100
    ) -> list[Row]:
        tokens = sorted(set(terms(query)))
        if not tokens:
            return []
        # Keep the full authorized corpus for N, average length and term frequency.
        # Fetch version and hash by their generation keys only for the ranked hits.
        statement = f"""
            WITH chunks AS MATERIALIZED (
                SELECT e.memory_id, s.ordinal, s.doc_length
                FROM ({eligible}) e JOIN knowledge.memory_search_chunks s USING (memory_id)
                WHERE s.generation_id = %s
            ), stats AS MATERIALIZED (
                SELECT count(*) n, avg(doc_length) avgdl FROM chunks
            ), hits AS (
                SELECT c.*, p.tf, count(*) OVER (PARTITION BY p.term) df
                FROM knowledge.memory_term_postings p JOIN chunks c USING (memory_id, ordinal)
                WHERE p.generation_id = %s AND p.term = ANY(%s)
            ), ranked AS MATERIALIZED (
                SELECT memory_id, ordinal,
                       sum(ln(1+(n-df+0.5)/(df+0.5))*tf*2.2/
                           (tf+1.2*(0.25+0.75*doc_length/nullif(avgdl,0))))::float8 score
                FROM hits CROSS JOIN stats
                GROUP BY memory_id, ordinal
                ORDER BY score DESC, memory_id, ordinal LIMIT %s
            )
            SELECT r.*,
                   (SELECT d.version FROM knowledge.memory_search_documents d
                    WHERE d.generation_id = %s AND d.memory_id = r.memory_id) AS version,
                   (SELECT c.content_hash FROM knowledge.memory_search_chunks c
                    WHERE c.generation_id = %s AND c.memory_id = r.memory_id
                      AND c.ordinal = r.ordinal) AS content_hash
            FROM ranked r ORDER BY score DESC, memory_id, ordinal
        """
        return IndexService._score_full_corpus(
            c, statement, (*params, gen, gen, tokens, candidate_k, gen, gen)
        )

    @staticmethod
    def _score_full_corpus(c: Conn, statement: str, parameters: Sequence[Any]) -> list[Row]:
        # Scope predicates traverse the authorized-source view. PostgreSQL can
        # underestimate their cardinality and repeatedly scan a complete corpus
        # in the lexical or exact-vector plan. Preserve settings for later ANN work.
        previous = c.execute(
            "SELECT current_setting('enable_nestloop') nestloop,current_setting('jit') jit"
        ).fetchone()
        assert previous
        c.execute("SELECT set_config('enable_nestloop','off',true),set_config('jit','off',true)")
        ranked = c.execute(statement, parameters).fetchall()
        c.execute(
            "SELECT set_config('enable_nestloop',%s,true),set_config('jit',%s,true)",
            (previous["nestloop"], previous["jit"]),
        )
        return ranked

    @staticmethod
    def _dense(
        c: Conn,
        eligible: str,
        params: list[Any],
        gen: UUID,
        vec: str,
        path: str,
        candidate_k: int = 100,
    ) -> tuple[list[Row], str]:
        sql = (
            "SELECT c.memory_id,c.ordinal,e.version,c.content_hash,c.embedding <=> %s::vector d "
            "FROM knowledge.memory_search_chunks c JOIN (" + eligible + ") e USING(memory_id) "
            "WHERE c.generation_id=%s "
        )
        arguments = [vec, *params, gen]
        if path != "exact":
            threshold = candidate_k if path == "ann" else max(2000, candidate_k)
            count = c.execute(
                "SELECT count(*) n FROM (SELECT 1 FROM knowledge.memory_search_chunks c "
                "JOIN (" + eligible + ") e USING(memory_id) WHERE c.generation_id=%s "
                "LIMIT %s) x",
                (*params, gen, threshold),
            ).fetchone()
            assert count
            if count["n"] >= threshold or path == "ann":
                stmt, binds = IndexService._ann_query(c, eligible, params, gen, vec, candidate_k)
                plan = c.execute("EXPLAIN (FORMAT JSON) " + stmt, binds).fetchone()
                if plan and '"memory_search_cosine"' in _object(plan["QUERY PLAN"]):
                    rows = c.execute(stmt, binds).fetchall()
                    if len(rows) >= min(count["n"], candidate_k):
                        return [{**r, "score": 1.0 - r["d"]} for r in rows], "ann"
        # Materializing eligible distances prevents the planner selecting an ANN index.
        rows = IndexService._score_full_corpus(
            c,
            "WITH distances AS MATERIALIZED (" + sql + ") SELECT *,1-d score "
            "FROM distances ORDER BY d,memory_id,ordinal LIMIT %s",
            [*arguments, candidate_k],
        )
        return rows, "exact"

    @staticmethod
    def _ann_query(
        c: Conn, eligible: str, params: list[Any], gen: UUID, vec: str, candidate_k: int = 100
    ) -> tuple[str, list[Any]]:
        c.execute("SET LOCAL hnsw.iterative_scan='strict_order'")
        c.execute("SET LOCAL hnsw.ef_search=200")
        c.execute("SET LOCAL jit=off")
        c.execute("SET LOCAL enable_sort=off")
        c.execute("SET LOCAL enable_seqscan=off")
        # Probe the same authorized source/version for each visited chunk. One document
        # version exists per generation. Only eligible chunks count toward the outer LIMIT.
        stmt = (
            "WITH permitted AS NOT MATERIALIZED (" + eligible + "), ranked AS MATERIALIZED ("
            "SELECT c.memory_id,c.ordinal,c.content_hash,p.version,c.embedding <=> %s::vector d "
            "FROM knowledge.memory_search_chunks c JOIN LATERAL ("
            "SELECT e.version FROM permitted e WHERE e.memory_id=c.memory_id LIMIT 1"
            ") p ON true WHERE c.generation_id=%s ORDER BY d LIMIT %s) "
            "SELECT * FROM ranked ORDER BY d,memory_id,ordinal"
        )
        return stmt, [*params, vec, gen, candidate_k]

    @staticmethod
    def _fuse(lexical: list[Row], dense: list[Row]) -> list[Row]:
        chunks: dict[tuple[UUID, int], Row] = {}
        for name, ranking in (("lexical", lexical), ("dense", dense)):
            for rank, row in enumerate(ranking, 1):
                key = row["memory_id"], row["ordinal"]
                hit = chunks.setdefault(
                    key,
                    {
                        "memory_id": row["memory_id"],
                        "version": row["version"],
                        "ordinal": row["ordinal"],
                        "content_hash": row["content_hash"],
                        "lexical_score": None,
                        "dense_score": None,
                        "lexical_rank": None,
                        "dense_rank": None,
                        "rrf_score": 0.0,
                    },
                )
                hit[name + "_score"] = float(row["score"])
                hit[name + "_rank"] = rank
                hit["rrf_score"] += 1.0 / (60 + rank)
        parents: dict[UUID, Row] = {}
        for hit in sorted(
            chunks.values(), key=lambda h: (-h["rrf_score"], h["memory_id"], h["ordinal"])
        ):
            parents.setdefault(hit["memory_id"], hit)
        return list(parents.values())
