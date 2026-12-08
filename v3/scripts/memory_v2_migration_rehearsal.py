"""Rehearse an upgrade of synthetic v1 data in two new isolated local databases.

Run from v3 with the frozen runtime, pg_dump/pg_restore and the prepared BGE worker.
Only the administrator's loopback connection from Settings is used to CREATE/DROP
the two random databases owned by this invocation. No existing DB is migrated.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from mgar_v3.coordination.engine import Engine
from mgar_v3.domain import DomainError, digest
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.settings import ROOT, Settings
from mgar_v3.store.migrate import migrate

SCOPE = ("mi2-rehearsal", "fixture/recovery", "operator")


def write(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, default=str, ensure_ascii=False, indent=2) + "\n")


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def seed(dsn: str, cas: ArtifactStore) -> tuple[UUID, UUID]:
    """Construct old ready KB and typed memory rows under all original SQL protections."""
    thread, mandate, ticket, run = (uuid4() for _ in range(4))
    with psycopg.connect(dsn) as c:
        owners = [uuid4(), uuid4()]
        for n, user in enumerate(owners):
            c.execute(
                "INSERT INTO app.web_accounts(user_id,username,password_hash,is_owner) "
                "VALUES(%s,%s,'fixture-unusable',false)", (user, f"rehearsal-member-{n}"),
            )
        for tenant, user in ((SCOPE[0], owners[0]), (SCOPE[0], owners[1]), ("other", owners[0])):
            mid = uuid4()
            c.execute(
                "INSERT INTO app.personal_memory_items(memory_id,tenant_id,user_id,kind,subject,"
                "current_version) VALUES(%s,%s,%s,'preference','bookmarks',1)", (mid, tenant, user),
            )
            c.execute(
                "INSERT INTO app.personal_memory_versions(memory_id,version,content,source,"
                "recall_policy,status) VALUES(%s,1,%s,%s,'scope_only','active')",
                (mid, f"Synthetic bookmark {mid}", Jsonb({"kind": "user_confirmed"})),
            )
        c.execute(
            "INSERT INTO app.threads(thread_id,project_id,repository,external_key) "
            "VALUES(%s,%s,%s,'rehearsal')",
            (thread, *SCOPE[:2]),
        )
        c.execute(
            "INSERT INTO app.mandates(mandate_id,project_id,actor,scope,policy_version,"
            "execution_mode) VALUES(%s,%s,%s,'{}','rehearsal','fixture')",
            (mandate, SCOPE[0], SCOPE[2]),
        )
        c.execute(
            "INSERT INTO app.tickets(ticket_id,mandate_id,thread_id,status,outcome) "
            "VALUES(%s,%s,%s,'ended','succeeded')",
            (ticket, mandate, thread),
        )
        c.execute(
            "INSERT INTO app.runs(run_id,ticket_id,attempt_no,input_revision,graph_version,"
            "execution_mode,status,question) VALUES(%s,%s,1,1,'r1-quotes-v1','fixture',"
            "'succeeded','fixture')",
            (run, ticket),
        )
        for k, body in (
            ("working", "transient"),
            ("procedural", "unqualified recipe"),
            ("semantic", "The cobalt retention window is seven days."),
        ):
            mid = uuid4()
            h = cas.put(body.encode())
            c.execute(
                "INSERT INTO app.artifacts(content_hash,byte_count) VALUES(%s,%s)",
                (h, len(body.encode())),
            )
            c.execute(
                "INSERT INTO knowledge.memory_records(memory_id,memory_kind,project_id,"
                "repository,actor,scope_kind,scope_key,subject_key,summary_hash,confidence,"
                "verification_status) VALUES(%s,%s,%s,%s,%s,'repository',%s,%s,%s,"
                "0.8,'supported')",
                (mid, k, *SCOPE, SCOPE[1], k, h),
            )
            if k == "working":
                c.execute(
                    "INSERT INTO knowledge.memory_working VALUES(%s,%s,now()+interval '1 day')",
                    (mid, run),
                )
            elif k == "procedural":
                c.execute(
                    "INSERT INTO knowledge.memory_procedural VALUES(%s,'recipe',%s,3,0)", (mid, h)
                )
            else:
                c.execute(
                    "INSERT INTO knowledge.memory_semantic VALUES(%s,'cobalt','retention',"
                    "'seven days')",
                    (mid,),
                )
        body = "Cobalt audit archive preserves seven days."
        h = cas.put(body.encode())
        c.execute(
            "INSERT INTO app.artifacts(content_hash,byte_count) VALUES(%s,%s)", (h, len(body))
        )
        doc, version, chunk = uuid4(), uuid4(), uuid4()
        c.execute(
            "INSERT INTO knowledge.documents(document_id,project_id,repository,owner,"
            "source_uri,title) VALUES(%s,%s,%s,%s,'kb://rehearsal/cobalt','retention')",
            (doc, *SCOPE),
        )
        c.execute(
            "INSERT INTO knowledge.document_versions(version_id,document_id,source_version,"
            "raw_hash,media_type) VALUES(%s,%s,'v1',%s,'text/plain')",
            (version, doc, h),
        )
        c.execute(
            "INSERT INTO knowledge.chunks VALUES(%s,%s,%s,%s,%s,%s,2)",
            (chunk, version, h, body, Jsonb({"line": 1}), Jsonb({"cobalt": 1, "audit": 1})),
        )
        snaps = []
        for dimension in (300, 384):
            sid = uuid4()
            cfg = {"model": f"historical-fixture-{dimension}", "dim": dimension}
            c.execute(
                "INSERT INTO knowledge.snapshots(snapshot_id,project_id,repository,actor,"
                "status,config,config_hash,dimension) VALUES(%s,%s,%s,%s,'building',%s,%s,%s)",
                (sid, *SCOPE, Jsonb(cfg), digest(cfg), dimension),
            )
            v = [1.0] + [0.0] * (dimension - 1)
            c.execute(
                "INSERT INTO knowledge.snapshot_chunks VALUES (%s,%s,%s::vector)",
                (sid, chunk, json.dumps(v)),
            )
            c.execute(
                "UPDATE knowledge.snapshots SET status='ready',manifest_hash=%s "
                "WHERE snapshot_id=%s",
                (digest([str(chunk)]), sid),
            )
            snaps.append(sid)
        c.execute("INSERT INTO knowledge.active_snapshots VALUES(%s,%s,%s,%s)", (*SCOPE, snaps[-1]))
    return snaps[0], snaps[1]


def state(dsn: str, cas: ArtifactStore) -> dict:
    with psycopg.connect(dsn) as c:
        versions = c.execute("SELECT name FROM app.schema_migrations ORDER BY name").fetchall()
        docs = c.execute(
            "SELECT chunk_id,version_id,content_hash,text_content FROM "
            "knowledge.chunks ORDER BY chunk_id"
        ).fetchall()
        assert all(cas.read(r[2]).decode() == r[3] for r in docs)
        records = c.execute(
            "SELECT memory_id,memory_kind,summary_hash,status FROM "
            "knowledge.memory_records ORDER BY memory_id"
        ).fetchall()
        return {
            "migrations": [v[0] for v in versions],
            "memory": records,
            "personal": c.execute(
                "SELECT i.tenant_id,i.user_id,i.memory_id,v.version,"
                "encode(sha256(convert_to(v.content,'UTF8')),'hex') "
                "FROM app.personal_memory_items i JOIN app.personal_memory_versions v "
                "USING(memory_id) ORDER BY i.tenant_id,i.user_id,i.memory_id,v.version"
            ).fetchall(),
            "knowledge_sources": [r[:3] for r in docs],
            "kb_vectors": c.execute(
                "SELECT vector_dims(embedding),count(*) FROM "
                "knowledge.snapshot_chunks GROUP BY 1 ORDER BY 1"
            ).fetchall(),
            "cas": {p.name: checksum(p) for p in sorted(cas.root.glob("*/*")) if p.is_file()},
        }


def rehearsal() -> Path:
    settings = Settings()
    admin = settings.database_url.get_secret_value()
    pg = conninfo_to_dict(admin)
    if pg.get("host") not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Use the task-specific loopback PostgreSQL service")
    token = uuid4().hex
    prefix = "mgar_mi2_rehearsal_" + token
    src, restored = prefix + "_src", prefix + "_copy"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    evidence = (
        ROOT.parent
        / "docs/memory-intelligence-v2/evidence/.local"
        / ("mi2-migration-" + stamp + "-" + token[:6])
    )
    evidence.mkdir(mode=0o700, parents=True)
    print(evidence, flush=True)
    src_dsn, dst_dsn = (make_conninfo(admin, dbname=n) for n in (src, restored))
    created: list[str] = []
    sequence = 0
    source_cas, restored_path = ArtifactStore(evidence / "source-cas"), evidence / "restore-cas"
    env = {
        **os.environ,
        "PGHOST": pg["host"],
        "PGPORT": pg.get("port", "5432"),
        "PGUSER": pg["user"],
        "PGPASSWORD": pg.get("password", ""),
        "MGAR_V3_DATABASE_URL": dst_dsn,
        "MGAR_V3_ARTIFACT_ROOT": str(restored_path),
        "MGAR_V3_PROJECT_ID": SCOPE[0],
        "MGAR_V3_REPOSITORY": SCOPE[1],
        "MGAR_V3_LOCAL_ACTOR": SCOPE[2],
        "MGAR_V3_ALLOWED_ACTORS": json.dumps([SCOPE[2]]),
        "MGAR_V3_RAG_MODE": "local",
        "MGAR_V3_MEMORY_ALLOW_UNKNOWN_SOURCES": "true",
        "MGAR_V3_MEMORY_RETRIEVAL_MODE": "hybrid",
    }

    def command(args: list[str], label: str, *, expected=0, db=restored):
        nonlocal sequence
        sequence += 1
        out = evidence / f"{sequence:02d}-{label}.log"
        r = subprocess.run(
            args,
            env={**env, "PGDATABASE": db},
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        out.write_bytes(r.stdout)
        with (evidence / "commands.log").open("a") as f:
            print(json.dumps({"argv": args, "exit": r.returncode, "output": out.name}), file=f)
        if r.returncode != expected:
            raise RuntimeError(f"{label} returned {r.returncode}; see {out.name}")

    def cli(op: str, *items: str, expected=0):
        dest = evidence / f"{sequence + 1:02d}-{op}.json"
        command(
            [sys.executable, "-m", "mgar_v3.cli", "memory", op, *items, "--output", str(dest)],
            op,
            expected=expected,
        )
        return json.loads(dest.read_text()), str(dest)

    try:
        with psycopg.connect(admin, autocommit=True) as c:
            for name in (src, restored):
                c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
                created.append(name)
        old = evidence / "baseline-migrations"
        old.mkdir()
        for file in (ROOT / "migrations").glob("*.sql"):
            if int(file.name.split("_")[0]) <= 63:
                shutil.copy2(file, old / file.name)
        migrate(src_dsn, old)
        s300, s384 = seed(src_dsn, source_cas)
        before = state(src_dsn, source_cas)
        write(evidence / "before.json", before)
        assert before["kb_vectors"] == [(300, 1), (384, 1)]
        archive = evidence / "baseline.pgdump"
        command(["pg_dump", "-Fc", "-f", str(archive)], "dump", db=src)
        shutil.copytree(source_cas.root, evidence / "backup-cas")
        shutil.copytree(evidence / "backup-cas", restored_path)
        restored_cas = ArtifactStore(restored_path)
        command(
            [
                "pg_restore",
                "--single-transaction",
                "--exit-on-error",
                "--dbname",
                restored,
                str(archive),
            ],
            "restore",
        )
        assert state(dst_dsn, restored_cas) == before
        applied = migrate(dst_dsn)
        assert migrate(dst_dsn) == []
        cli("model-doctor")
        inv, manifest = cli("inventory", "--scope", "all-authorized")
        dry, _ = cli("backfill", "--manifest", manifest, "--dry-run")
        eligible = {tuple(s["namespace"]): s["eligible"] for s in inv["namespaces"]}
        personal = [r for r in before["personal"] if r[0] == SCOPE[0]]
        project_ns = ("engineering", *SCOPE)
        assert dry["dry_run"] and eligible == {
            project_ns: 1, **{("personal", r[0], str(r[1])): 1 for r in personal},
        }
        built, _ = cli("index-build", "--manifest", manifest)
        generations = {tuple(g["namespace"]): g for g in built["generations"]}
        assert generations.keys() == eligible.keys()
        assert all(g["previous_generation"] is None for g in generations.values())
        gen = generations[project_ns]["generation_id"]
        for ns, entry in generations.items():
            if ns[0] == "personal":
                check, _ = cli("index-verify", "--generation", entry["generation_id"])
                assert check["eligible"] == 1
                cli("index-activate", "--generation", entry["generation_id"],
                    "--expected-active", "none")
        verified, _ = cli("index-verify", "--generation", gen)
        assert verified["eligible"] == 1
        wrong, _ = cli("search", "--query", "cobalt", "--include-unknown")
        assert (
            wrong["degraded_reason"] == "MEMORY_INDEX_NOT_READY"
            and wrong["actual_mode"] == "unavailable"
        )
        preview, _ = cli(
            "search",
            "--query",
            "cobalt",
            "--generation",
            gen,
            "--evaluation-only",
            "--include-unknown",
        )
        assert len(preview["hits"]) == 1 and preview["mode"] == "hybrid"
        cli("index-activate", "--generation", gen, "--expected-active", "none")
        hits, _ = cli("search", "--query", "cobalt", "--include-unknown")
        assert hits["generation_id"] == gen and hits["hits"] == preview["hits"]
        built2, _ = cli("index-build", "--manifest", manifest)
        next_gens = {tuple(g["namespace"]): g for g in built2["generations"]}
        gen2 = next_gens[project_ns]["generation_id"]
        assert next_gens[project_ns]["previous_generation"] == gen
        for ns, entry in next_gens.items():
            if ns[0] == "personal":
                old_gen = generations[ns]["generation_id"]
                assert old_gen == entry["previous_generation"]
                cli("index-verify", "--generation", entry["generation_id"])
                cli("index-activate", "--generation", entry["generation_id"],
                    "--expected-active", old_gen)
                cli("cleanup-index", "--generation", old_gen)
        cli("index-verify", "--generation", gen2)
        cli("index-activate", "--generation", gen2, "--expected-active", gen)
        cli("cleanup-index", "--generation", gen)
        new, _ = cli("legacy-rebuild", "--snapshot-id", str(s384))
        old_targets, targets = cli("legacy-inventory")
        assert {t["snapshot_id"] for t in old_targets["targets"]} == {str(s300), str(s384)}
        cli("cleanup-legacy", "--manifest", targets, "--dry-run")
        with psycopg.connect(dst_dsn, autocommit=True) as reader:
            reader.execute(
                "SELECT pg_advisory_lock_shared(hashtextextended(%s,0))",
                (f"knowledge-snapshot:{s300}",),
            )
            blocked, _ = cli("cleanup-legacy", "--manifest", targets, "--execute", expected=1)
            assert blocked["reason"] == "SNAPSHOT_READERS_ACTIVE"
        done, _ = cli("cleanup-legacy", "--manifest", targets, "--execute")
        again, _ = cli("cleanup-legacy", "--manifest", targets, "--execute")
        assert all(row["state"] == "already_retired" for row in again["targets"])
        after = state(dst_dsn, restored_cas)
        write(evidence / "after.json", after)
        assert after["kb_vectors"] == [(1024, 1)]
        assert (
            after["cas"] == before["cas"]
            and after["knowledge_sources"] == before["knowledge_sources"]
        )
        assert [r[:3] for r in after["memory"]] == [r[:3] for r in before["memory"]]
        assert after["personal"] == before["personal"]
        assert any(
            kind == "working" and status == "revoked" for _, kind, _, status in after["memory"]
        )
        assert state(src_dsn, source_cas) == before
        with psycopg.connect(dst_dsn) as c:
            assert c.execute(
                "SELECT count(*) FROM knowledge.memory_index_sources WHERE kind='procedural'"
            ).fetchone() == (0,)
            assert c.execute(
                "SELECT status,stale_reason FROM knowledge.memory_records "
                "WHERE memory_kind='procedural'"
            ).fetchall() == [("stale", "PENDING_V2_VALIDATION")]
            history = c.execute(
                "SELECT status,count(*) FROM knowledge.snapshots GROUP BY 1 ORDER BY 1"
            ).fetchall()
            assert history == [("ready", 1), ("retired", 2)]
        restored_settings = settings.model_copy(update={
            "database_url": SecretStr(dst_dsn), "artifact_root": restored_path,
            "project_id": SCOPE[0], "repository": SCOPE[1], "local_actor": SCOPE[2],
            "allowed_actors": (SCOPE[2],), "memory_retrieval_mode": "hybrid",
        })
        restored_engine = Engine(restored_settings, restored_cas)
        denied_reads = 0
        try:
            store = restored_engine.personal_memory
            for _, owner, mid, _, content_hash in personal:
                exported = store.get(owner, mid)
                assert exported.user_id == owner and exported.tenant_id == SCOPE[0]
                assert hashlib.sha256(exported.content.encode()).hexdigest() == content_hash
                assert [r.memory_id for r in store.recall(owner, query="bookmark")] == [mid]
                for _, _, other_id, _, _ in before["personal"]:
                    if other_id != mid:
                        try:
                            store.get(owner, other_id)
                        except DomainError as exc:
                            assert exc.status == 404
                            denied_reads += 1
                        else:
                            raise AssertionError("Owner read another account or tenant record")
            with restored_engine.transaction() as conn:
                assert not conn.execute(
                    "SELECT 1 FROM knowledge.memory_search_chunks c "
                    "JOIN knowledge.memory_index_generations g USING(generation_id) "
                    "WHERE g.namespace->>0='engineering' AND c.memory_id=ANY(%s)",
                    ([r[2] for r in before["personal"]],),
                ).fetchone()
            _, owner, key, version, _ = personal[0]
            store.delete(owner, key, version)
            assert not store.recall(owner, query="bookmark")
            index = IndexService(restored_settings, engine=restored_engine)
            for _ in range(10):
                if not index.run_once():
                    break
            with restored_engine.transaction() as conn:
                assert not conn.execute(
                    "SELECT 1 FROM knowledge.memory_search_chunks WHERE memory_id=%s", (key,)
                ).fetchone()
            assert store.get(personal[1][1], personal[1][2]).memory_id == personal[1][2]
        finally:
            restored_engine.close()
        write(
            evidence / "rehearsal.json",
            {
                "result": "PASS",
                "isolated": True,
                "actual_data_gate": "BLOCKED",
                "tested_head": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], text=True
                ).strip(),
                "archive_sha256": checksum(archive),
                "applied": applied,
                "first_generation": gen,
                "active_generation": gen2,
                "signature": verified["signature"],
                "documents": 1,
                "personal": {
                    "backup_and_restore_rows": len(before["personal"]),
                    "tenant_scoped_generations": len(personal),
                    "cross_account_or_tenant_reads_denied": denied_reads,
                    "owner_scoped_exports_verified": len(personal),
                    "engineering_index_personal_hits": 0,
                    "delete_isolation": "PASS",
                },
                "kb_replacement": new["replacement_id"],
                "retirements": done,
                "source_intact": True,
            },
        )
    finally:
        with psycopg.connect(admin, autocommit=True) as c:
            for name in reversed(created):
                assert name in (src, restored)
                c.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
    return evidence


if __name__ == "__main__":
    rehearsal()
