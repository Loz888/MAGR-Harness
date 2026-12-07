"""Scoped inventory, explicit rebuild and fenced retirement of R4 snapshots."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid5

from psycopg.types.json import Jsonb
from redis import Redis
from redis.exceptions import RedisError

from mgar_v3.domain import DomainError, digest
from mgar_v3.rag.bge import BGEClient

if TYPE_CHECKING:
    from mgar_v3.coordination.engine import Engine


def _scope(engine: Engine) -> tuple[str, str, str]:
    return engine.settings.project_id, engine.settings.repository.lower(), engine.knowledge.actor()


def _membership(conn: Any, snapshot_id: UUID) -> list[dict[str, Any]]:
    return [
        {"id": str(row["chunk_id"]), "hash": row["content_hash"], "dimension": row["dimension"]}
        for row in conn.execute(
            "SELECT c.chunk_id,c.content_hash,vector_dims(m.embedding) AS dimension "
            "FROM knowledge.snapshot_chunks m JOIN knowledge.chunks c USING(chunk_id) "
            "WHERE m.snapshot_id=%s ORDER BY c.chunk_id",
            (snapshot_id,),
        ).fetchall()
    ]


def inventory_legacy(engine: Engine) -> dict[str, Any]:
    scope = _scope(engine)
    config_hash = digest(engine.knowledge.config())
    with engine.transaction() as conn:
        active = engine.knowledge.active()
        snapshots = conn.execute(
            "SELECT snapshot_id,config_hash FROM knowledge.snapshots WHERE "
            "(project_id,repository,actor)=(%s,%s,%s) AND status='ready' "
            "AND config_hash<>%s ORDER BY snapshot_id",
            (*scope, config_hash),
        ).fetchall()
        targets = []
        for old in snapshots:
            members = _membership(conn, old["snapshot_id"])
            targets.append(
                {
                    "snapshot_id": str(old["snapshot_id"]),
                    "config_hash": old["config_hash"],
                    "members_sha256": digest(members),
                    "count": len(members),
                    "dimensions": sorted({m["dimension"] for m in members}),
                }
            )
        # Inspect the untyped vector column itself, including incomplete snapshots.
        # A stranded non-ready generation remains operator-visible outside the ready
        # retirement list and cannot disappear from an inventory denominator.
        vector_inventory = conn.execute(
            "SELECT s.status,s.config_hash,vector_dims(c.embedding) AS dimension,"
            "count(*) AS vectors FROM knowledge.snapshots s JOIN knowledge.snapshot_chunks c "
            "USING(snapshot_id) WHERE (s.project_id,s.repository,s.actor)=(%s,%s,%s) "
            "GROUP BY s.status,s.config_hash,vector_dims(c.embedding) ORDER BY 1,2,3",
            scope,
        ).fetchall()
        return {
            "schema": "knowledge-snapshot-retirement-v1",
            "vector_inventory": vector_inventory,
            "legacy_vector_rows": sum(
                group["vectors"]
                for group in vector_inventory
                if group["dimension"] != 1024 or group["config_hash"] != config_hash
            ),
            "scope": list(scope),
            "replacement_id": str(active) if active else None,
            "targets": targets,
        }


def rebuild_legacy(engine: Engine, snapshot_id: UUID) -> UUID:
    scope = _scope(engine)
    config = engine.knowledge.config()
    embedder, _ = engine.knowledge.backend()
    if not isinstance(embedder, BGEClient):
        raise DomainError("BGE_REQUIRED", "Knowledge migration requires the frozen BGE service")
    new = uuid5(snapshot_id, digest(config))
    with engine.transaction() as conn:
        if new == engine.knowledge.active():
            return new
        old, rows, revision = engine.knowledge.eligible(snapshot_id, scope[2])
        if snapshot_id != engine.knowledge.active():
            raise DomainError("SNAPSHOT_CONFLICT", "Requested source is no longer current")
        if old["config_hash"] == digest(config):
            return snapshot_id
    vectors = engine.knowledge._document_vectors(embedder, rows)
    with engine.transaction() as conn:
        active = conn.execute(
            "SELECT snapshot_id FROM knowledge.active_snapshots WHERE "
            "(project_id,repository,actor)=(%s,%s,%s) FOR UPDATE",
            scope,
        ).fetchone()
        if (
            not active
            or active["snapshot_id"] != snapshot_id
            or engine.knowledge.eligible(snapshot_id, scope[2])[2] != revision
        ):
            raise DomainError("SNAPSHOT_CONFLICT", "Source changed during BGE rebuild")
        conn.execute(
            "INSERT INTO knowledge.snapshots(snapshot_id,project_id,repository,actor,status,"
            "config,config_hash,dimension) VALUES(%s,%s,%s,%s,'building',%s,%s,1024)",
            (new, *scope, Jsonb(config), digest(config)),
        )
        for row, vector in zip(rows, vectors, strict=True):
            conn.execute(
                "INSERT INTO knowledge.snapshot_chunks VALUES(%s,%s,%s::vector)",
                (new, row["chunk_id"], json.dumps(vector)),
            )
        expected = sorted((str(row["chunk_id"]), row["content_hash"]) for row in rows)
        indexed = _membership(conn, new)
        if expected != [(m["id"], m["hash"]) for m in indexed] or any(
            m["dimension"] != 1024 for m in indexed
        ):
            raise DomainError("BGE_COVERAGE_FAILED", "Replacement differs from the source manifest")
        conn.execute(
            "UPDATE knowledge.snapshots SET status='ready',manifest_hash=%s WHERE snapshot_id=%s",
            (digest(indexed), new),
        )
        conn.execute(
            "UPDATE knowledge.active_snapshots SET snapshot_id=%s WHERE "
            "(project_id,repository,actor)=(%s,%s,%s)",
            (new, *scope),
        )
    return new


def cleanup_legacy(engine: Engine, manifest: dict[str, Any], *, execute: bool) -> dict[str, Any]:
    scope = _scope(engine)
    config = engine.knowledge.config()
    if (
        manifest.get("scope") != list(scope)
        or config["embedding_mode"] != "bge_m3"
        or manifest.get("schema") != "knowledge-snapshot-retirement-v1"
    ):
        raise DomainError("KNOWLEDGE_MANIFEST_SCOPE", "Expected a matching BGE retirement manifest")
    result: list[dict[str, Any]] = []
    keys: set[str] = set()
    with engine.transaction() as conn:
        replacement = conn.execute(
            "SELECT s.snapshot_id,s.config_hash,s.status FROM knowledge.active_snapshots a "
            "JOIN knowledge.snapshots s USING(snapshot_id) WHERE "
            "(a.project_id,a.repository,a.actor)=(%s,%s,%s) FOR UPDATE OF a",
            scope,
        ).fetchone()
        if (
            not replacement
            or replacement["status"] != "ready"
            or str(replacement["snapshot_id"]) != manifest["replacement_id"]
            or replacement["config_hash"] != digest(config)
        ):
            raise DomainError("BGE_NOT_ACTIVE", "A verified current BGE replacement is required")
        _, visible, _ = engine.knowledge.eligible(replacement["snapshot_id"], scope[2])
        current = {str(r["chunk_id"]) for r in visible}
        current_docs = {str(r["document_id"]): r["version_id"] for r in visible}
        for target in sorted(manifest["targets"], key=lambda t: t["snapshot_id"]):
            old = UUID(target["snapshot_id"])
            row = conn.execute(
                "SELECT status,config_hash FROM knowledge.snapshots WHERE snapshot_id=%s "
                "AND (project_id,repository,actor)=(%s,%s,%s) FOR UPDATE",
                (old, *scope),
            ).fetchone()
            if (
                not row
                or row["config_hash"] != target["config_hash"]
                or old == replacement["snapshot_id"]
            ):
                raise DomainError("KNOWLEDGE_MANIFEST_CHANGED", "Legacy target changed")
            # A trace is committed only after its cache key was used. Scope every deletion
            # to this frozen snapshot and actor. Untouched 600s entries expire normally.
            traces = conn.execute(
                "SELECT DISTINCT request_hash,scope_hash,config_hash FROM knowledge.search_traces "
                "WHERE snapshot_id=%s AND actor=%s",
                (old, scope[2]),
            ).fetchall()
            keys.update(
                "mgar:rag:"
                + digest(
                    {
                        "request": t["request_hash"],
                        "scope": t["scope_hash"],
                        "config": t["config_hash"],
                        "snapshot": str(old),
                    }
                )
                for t in traces
            )
            if row["status"] == "retired":
                receipt = conn.execute(
                    "SELECT replacement_id,source_manifest_hash "
                    "FROM knowledge.snapshot_retirements WHERE snapshot_id=%s",
                    (old,),
                ).fetchone()
                if (
                    not receipt
                    or receipt["source_manifest_hash"] != target["members_sha256"]
                    or receipt["replacement_id"] != replacement["snapshot_id"]
                ):
                    raise DomainError("KNOWLEDGE_MANIFEST_CHANGED", "Retirement receipt changed")
                result.append({"snapshot_id": str(old), "state": "already_retired"})
                continue
            pending = conn.execute(
                "SELECT 1 FROM app.runs r WHERE r.status NOT IN ('succeeded','failed','cancelled') "
                "AND (r.r4_requested_snapshots ? %s OR EXISTS (SELECT 1 FROM app.r4_context rc "
                "WHERE rc.run_id=r.run_id AND rc.knowledge_snapshot_ids ? %s)) LIMIT 1",
                (str(old), str(old)),
            ).fetchone()
            if pending:
                raise DomainError(
                    "SNAPSHOT_PINNED", "An unfinished run pins this knowledge snapshot"
                )
            members = _membership(conn, old)
            if digest(members) != target["members_sha256"] or row["config_hash"] == digest(config):
                raise DomainError("KNOWLEDGE_MANIFEST_CHANGED", "Legacy membership changed")
            _, eligible, _ = engine.knowledge.eligible(old, scope[2])
            # A historical version of a document can be replaced by its active newer version.
            if any(
                str(r["chunk_id"]) not in current
                and current_docs.get(str(r["document_id"]), r["version_id"]) == r["version_id"]
                for r in eligible
            ):
                raise DomainError("BGE_COVERAGE_FAILED", "Missing authorized knowledge source")
            if execute:
                locked = conn.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS ok",
                    (f"knowledge-snapshot:{old}",),
                ).fetchone()
                if not locked or not locked["ok"]:
                    raise DomainError("SNAPSHOT_READERS_ACTIVE", "Legacy readers are draining")
                conn.execute(
                    "INSERT INTO knowledge.snapshot_retirements VALUES (%s,%s,%s,%s,now())",
                    (old, replacement["snapshot_id"], digest(members), Jsonb(members)),
                )
                conn.execute(
                    "UPDATE knowledge.snapshots SET status='retired' WHERE snapshot_id=%s", (old,)
                )
                conn.execute("DELETE FROM knowledge.snapshot_chunks WHERE snapshot_id=%s", (old,))
            result.append(
                {
                    "snapshot_id": str(old),
                    "vectors": len(members),
                    "state": "retired" if execute else "eligible",
                }
            )
    removed = 0
    if execute and keys:
        try:
            with Redis.from_url(
                engine.settings.redis_url.get_secret_value(),
                socket_timeout=1,
                socket_connect_timeout=1,
            ) as cache:
                for key in sorted(keys):
                    removed += int(cache.delete(key))
        except (RedisError, OSError) as exc:
            raise DomainError(
                "LEGACY_CACHE_PENDING",
                "Retirement committed. Replay this manifest to drain cache.",
                503,
            ) from exc
    return {
        "execute": execute,
        "targets": result,
        "cache_keys_in_traces": len(keys),
        "cache_keys_removed": removed,
    }
