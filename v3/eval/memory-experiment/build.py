"""Freeze and build a new isolated, resumable engineering-memory retrieval experiment."""

import argparse
import hashlib
import json
import math
import os
import resource
import subprocess
import time
from array import array
from collections import Counter
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from pydantic import SecretStr

from fixtures import samples, uid
from mgar_v3.coordination.engine import Engine
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory.hybrid import CONFIG_HASH, IndexService
from mgar_v3.rag.bge import BGEClient
from mgar_v3.rag.cross_encoder import CrossEncoderReranker
from mgar_v3.settings import Settings
from mgar_v3.store.migrate import migrate


def dump(path, value):
    tmp = path.with_suffix(path.suffix + ".partial")
    tmp.write_text(
        json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False, default=str) + "\n"
    )
    tmp.replace(path)


def read(path):
    return json.loads(path.read_bytes())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def source_files():
    root = Path(__file__).resolve().parents[2]
    return root, sorted(
        p
        for folder in ["src", "migrations", "eval/memory-experiment", "config/bge-runtime"]
        for p in (root / folder).rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    )


def source_digest():
    root, files = source_files()
    return sha(b"".join(str(p.relative_to(root)).encode() + b"\0" + p.read_bytes() for p in files))


def environment(out):
    name = read(out / "scope.json")["database"]
    if not (
        name.startswith("mi2x_")
        and len(name) == 37
        and all(ch in "0123456789abcdef" for ch in name[5:])
    ):
        raise ValueError("Expected a uniquely scoped experiment database")
    base = Settings()
    return base.model_copy(
        update=dict(
            database_url=SecretStr(
                make_conninfo(base.database_url.get_secret_value(), dbname=name)
            ),
            project_id="mi2bench",
            repository="eval/memory",
            local_actor="mi2eval",
            allowed_actors=["mi2eval"],
            artifact_root=out / "cas",
            allow_paid=False,
            memory_allow_unknown_sources=True,
        )
    )


def freeze(out, n, archive, encoder):
    out.mkdir(parents=True, mode=0o700, exist_ok=False)
    docs, cases = samples()
    historical = (archive / "corpus.json").read_bytes()
    if sha(historical) != read(archive / "freeze.json")["corpus.json"]:
        raise ValueError("Archived frozen source changed")
    old = json.loads(historical)
    for d in old[: n - len(docs)]:
        docs.append(
            dict(
                id=d["id"],
                subject=f"{d['subject']}:{d['serial']}",
                body=d["body"],
                project="mi2bench",
                repo="eval/memory",
                actor=d["actor"],
                commit=d["commit"],
                semantic=[d["subject"][:199], "describes", d["object"]],
            )
        )
    if len(docs) != n:
        raise ValueError("Representative corpus is bounded at 10K")
    dump(out / "corpus.json", docs)
    (out / "cases.jsonl").write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases)
    )
    stages = ["bm25", "dense", "hybrid", "hybrid_rerank"]
    dump(
        out / "manifest.json",
        dict(
            new_experiment=True,
            synthetic=True,
            source_commit=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            source_digest=source_digest(),
            source_count=n,
            archive_input_sha256=sha(historical),
            corpus_sha256=sha((out / "corpus.json").read_bytes()),
            cases_sha256=sha((out / "cases.jsonl").read_bytes()),
            qrels="binary",
            top_k=5,
            candidate_k=16,
            arms=stages,
            rrf_k=60,
            reranker_min_logit=Settings().memory_reranker_min_logit,
            thresholds={
                "recall5": 0.8,
                "precision5": 0.15,
                "ndcg5": 0.7,
                "no_answer_false_return": 0.25,
                "unauthorized": 0,
            },
            execution_mode="fixture",
            known_fixture_observations=sum("semantic" not in d for d in docs),
            include_unknown_legacy=True,
            archived_semantic_sources=sum("semantic" in d for d in docs),
            bge_signature=encoder.signature,
            reranker_signature=CrossEncoderReranker.signature,
            reranker_revision=CrossEncoderReranker.revision,
            index_config_hash=CONFIG_HASH,
            independent_families={
                s: len({q["family"] for q in cases if q["split"] == s}) for s in ("dev", "holdout")
            },
            warmups=1,
            perf_concurrency=[1, 5, 10, 50],
            generative_calls=0,
            cost_micros=0,
        ),
    )
    dump(out / "scope.json", dict(database="mi2x_" + uuid4().hex))


def fixture_host(conn, doc):
    tag = ":".join(doc[k] for k in ("project", "repo", "actor"))
    thread, ticket, run, mandate = [
        UUID(uid(role + ":" + tag)) for role in ("thread", "ticket", "run", "mandate")
    ]
    conn.execute(
        "INSERT INTO app.threads(thread_id,project_id,repository,external_key) "
        "VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (thread, doc["project"], doc["repo"], tag),
    )
    conn.execute(
        "INSERT INTO app.mandates(mandate_id,project_id,actor,scope,policy_version,execution_mode) "
        "VALUES(%s,%s,%s,'{}','synthetic-retrieval-v1','fixture') ON CONFLICT DO NOTHING",
        (mandate, doc["project"], doc["actor"]),
    )
    conn.execute(
        "INSERT INTO app.tickets(ticket_id,mandate_id,thread_id,status,outcome) "
        "VALUES(%s,%s,%s,'ended','succeeded') ON CONFLICT DO NOTHING",
        (ticket, mandate, thread),
    )
    conn.execute(
        "INSERT INTO app.runs(run_id,ticket_id,attempt_no,input_revision,graph_version,"
        "execution_mode,status,question) VALUES(%s,%s,1,1,'synthetic-retrieval-v1',"
        "'fixture','succeeded','Frozen quality observations') ON CONFLICT DO NOTHING",
        (run, ticket),
    )
    return ticket, run


def seed(out, s):
    dsn = s.database_url.get_secret_value()
    name = read(out / "scope.json")["database"]
    with psycopg.connect(Settings().database_url.get_secret_value(), autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone():
            c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    migrate(dsn)
    cas = ArtifactStore(s.artifact_root)
    docs = read(out / "corpus.json")
    with psycopg.connect(dsn) as conn:
        for i, d in enumerate(docs):
            h = cas.put(d["body"].encode())
            conn.execute(
                "INSERT INTO app.artifacts(content_hash,byte_count) VALUES(%s,%s) "
                "ON CONFLICT DO NOTHING",
                (h, len(d["body"].encode())),
            )
            kind = "semantic" if "semantic" in d else "episodic"
            ret = conn.execute(
                "INSERT INTO knowledge.memory_records(memory_id,memory_kind,project_id,"
                "repository,actor,scope_kind,scope_key,commit_sha,subject_key,summary_hash,confidence,"
                "verification_status,created_at) VALUES "
                "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,'supported',"
                "'2026-01-01'::timestamptz+%s*interval '1 second') ON CONFLICT(memory_id) DO "
                "NOTHING "
                "RETURNING 1",
                (
                    d["id"],
                    kind,
                    d["project"],
                    d["repo"],
                    d["actor"],
                    "commit" if d["commit"] else "repository",
                    d["commit"] or d["repo"],
                    d["commit"],
                    d["subject"],
                    h,
                    i,
                ),
            ).fetchone()
            if not ret:
                continue
            if kind == "semantic":
                conn.execute(
                    "INSERT INTO knowledge.memory_semantic VALUES (%s,%s,%s,%s)",
                    (d["id"], *d["semantic"]),
                )
            else:
                ticket, run = fixture_host(conn, d)
                conn.execute(
                    "INSERT INTO knowledge.memory_episodic(memory_id,ticket_id,run_id,event_kind,"
                    "occurred_at) VALUES(%s,%s,%s,'synthetic-observation',now())",
                    (d["id"], ticket, run),
                )
            if i % 200 == 199:
                conn.commit()


class VerifiedCache:
    """Prior fixture corpus only: strict content hash, current lock, real PG vectors and tokens."""

    def __init__(self, s, archive, old_env):
        self.signature = BGEClient(s).signature
        self.cache = {}
        self.counts = Counter(verified_cache_hits=0, real_new_passages=0)
        self.encoding_seconds = 0.0
        if old_env is None:
            # A fresh public-source-only build regenerates every document vector locally.
            return
        prior = read(archive / "scope.json")["database"]
        if not prior.startswith("mi2_eval_") or len(prior) != 41:
            raise ValueError("Unexpected archive")
        gen = read(archive / "generation-manifest.json")
        evidence = read(archive.parent / "scale-chunk-comparison.json")
        if (
            gen["signature"] != self.signature
            or evidence["manifest_hash"] != gen["manifest_hash"]
            or evidence["differing_documents"]
            or evidence["current_config_hash"] != CONFIG_HASH
        ):
            raise ValueError("Prior corpus lacks a matching exact-byte, token and protocol audit")
        # Explicit read-only transaction on the separately identified historical fixture database.
        old = Settings(_env_file=old_env).database_url.get_secret_value()
        with psycopg.connect(make_conninfo(old, dbname=prior), row_factory=dict_row) as c:
            c.execute("SET TRANSACTION READ ONLY")
            row = c.execute(
                "SELECT signature,config_hash,manifest_hash FROM "
                "knowledge.memory_index_generations "
                "WHERE generation_id=%s",
                (gen["generation_id"],),
            ).fetchone()
            if row != {k: gen[k] for k in ("signature", "config_hash", "manifest_hash")}:
                raise ValueError("Archived database differs from inspected manifest")
            for r in c.execute(
                "SELECT content_hash,body,token_count,embedding FROM "
                "knowledge.memory_search_chunks "
                "WHERE generation_id=%s",
                (gen["generation_id"],),
            ):
                if sha(r["body"].encode()) != r["content_hash"]:
                    raise ValueError("Archived body changed")
                v = array("f", map(float, r["embedding"][1:-1].split(",")))
                if (
                    len(v) != 1024
                    or not all(math.isfinite(x) for x in v)
                    or abs(math.hypot(*v) - 1) > 1e-4
                ):
                    raise ValueError("Archived BGE vector corrupt")
                self.cache[r["content_hash"]] = (v, r["token_count"])


class ArchivedProjectionIndex(IndexService):
    """Normal job transactions with explicit offline reuse of inspected archived chunks."""

    def __init__(self, settings, engine, cache):
        super().__init__(settings, engine=engine)
        self.cache = cache

    def _encode_passages(self, part, recover_slices):
        for offset, body in part:
            hit = self.cache.cache.get(sha(body.encode()))
            if hit is not None:
                vector, count = hit
                self.cache.counts["verified_cache_hits"] += 1
                yield ((offset, body), vector.tolist(), count)
                continue
            start = time.monotonic()
            fresh = list(super()._encode_passages([(offset, body)], recover_slices))
            self.cache.encoding_seconds += time.monotonic() - start
            self.cache.counts["real_new_passages"] += len(fresh)
            yield from fresh


def run(out, n, archive, old_env, resume):
    if not resume:
        freeze(out, n, archive, BGEClient(Settings()))
    s = environment(out)
    seed(out, s)
    cache = VerifiedCache(s, archive, old_env)
    engine = Engine(s, ArtifactStore(s.artifact_root))
    idx = ArchivedProjectionIndex(s, engine, cache)
    start = time.monotonic()
    gen = idx.create()
    dump(out / "generation.json", {"generation": gen})
    with (out / "build-progress.jsonl").open("a", buffering=1) as log:
        i = 0
        while idx.step(gen):
            i += 1
            if i % 50 == 0:
                print(
                    json.dumps({"processed_attempt": i, "ts": time.time(), **cache.counts}),
                    file=log,
                )
    verified = idx.verify(gen)
    dump(out / "generation-manifest.json", verified)
    idx.activate(gen, None)
    with idx.connect() as c:
        # One count per grouped dimension incl. excluded project/actors.
        groups = c.execute(
            "SELECT project_id,repository,actor,status,count(*) FROM knowledge.memory_records "
            "GROUP BY 1,2,3,4 ORDER BY 1,2,3"
        ).fetchall()
        size = c.execute(
            "SELECT relname,pg_total_relation_size(oid) bytes FROM pg_class WHERE "
            "relnamespace='knowledge'::regnamespace AND relname=ANY(%s) ORDER BY relname",
            (
                [
                    "memory_search_chunks",
                    "memory_search_cosine",
                    "memory_search_documents",
                    "memory_term_postings",
                ],
            ),
        ).fetchall()
        pgs = c.execute(
            "SELECT name,setting,unit FROM pg_settings WHERE name=ANY(%s) ORDER BY name",
            (
                [
                    "shared_buffers",
                    "work_mem",
                    "max_connections",
                    "effective_cache_size",
                    "server_version",
                ],
            ),
        ).fetchall()
        unique = c.execute(
            "SELECT count(DISTINCT content_hash) content_hashes,count(DISTINCT "
            "md5(embedding::text)) "
            "vector_hashes FROM knowledge.memory_search_chunks WHERE generation_id=%s",
            (gen,),
        ).fetchone()
    dump(
        out / "build.json",
        dict(
            raw=n,
            eligible=verified["eligible"],
            chunks=verified["chunks"],
            generation=gen,
            source_digest=source_digest(),
            manifest=verified["manifest_hash"],
            **unique,
            scopes=groups,
            real_bge_seconds=cache.encoding_seconds,
            **cache.counts,
            seconds=time.monotonic() - start,
            sizes=size,
            pg_settings=pgs,
            cpu=os.cpu_count(),
            rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        ),
    )
    engine.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--size", type=int, choices=[1000, 10000], required=True)
    p.add_argument("--verified-archive", type=Path, required=True)
    p.add_argument(
        "--archive-env",
        type=Path,
        help="Reuse verified vectors. Omit for fresh BGE encoding of all inputs.",
    )
    p.add_argument("--resume", action="store_true")
    a = p.parse_args()
    run(a.out.resolve(), a.size, a.verified_archive, a.archive_env, a.resume)
