"""Build a dedicated, recoverable PG/BGE measurement corpus. Never reuse operator DBs."""

import argparse
import hashlib
import io
import json
import os
import resource
import subprocess
import tarfile
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import psycopg
from corpus import BASE, dump, freeze
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from mgar_v3.coordination.engine import Engine
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.settings import ROOT, Settings
from mgar_v3.store.migrate import migrate


def environment(out):
    receipt = json.loads((out / "scope.json").read_text())
    name = receipt["database"]
    if not name.startswith("mi2_eval_") or len(name) != 41:
        raise ValueError("Expected an isolated benchmark database")
    base = Settings()
    dsn = make_conninfo(base.database_url.get_secret_value(), dbname=name)
    return base.model_copy(
        update={
            "database_url": SecretStr(dsn),
            "artifact_root": out / "cas",
            "local_actor": "mi2eval",
            # This historical, isolated corpus predates execution-mode receipts.
            "memory_allow_unknown_sources": True,
            "allowed_actors": ["mi2eval"],
            "project_id": "mi2bench",
            "repository": "eval/memory",
        }
    )


def setup(out, count):
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    source = out / "audit"
    archive = subprocess.check_output(
        ["git", "-C", str(ROOT.parent), "archive", BASE, "v3/src", "v3/config"]
    )
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as contents:
        contents.extractall(source, filter="data")
    docs, queries = freeze(source / "v3", count)
    # Relevance, corpus chronology and split are on disk before the first embed or search.
    dump(out / "corpus.json", docs)
    dump(out / "queries.json", queries)
    dump(
        out / "freeze.json",
        {
            p: hashlib.sha256((out / p).read_bytes()).hexdigest()
            for p in ("corpus.json", "queries.json")
        },
    )
    name = "mi2_eval_" + uuid4().hex
    dump(out / "scope.json", {"database": name, "count": count, "base": BASE})
    base = Settings()
    with psycopg.connect(base.database_url.get_secret_value(), autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    s = environment(out)
    migrate(s.database_url.get_secret_value())
    service = IndexService(s)
    with service.connect() as c:
        with c.cursor() as cur:
            for d in docs:
                content = d["body"].encode()
                h = service.cas.put(content)
                cur.execute(
                    "INSERT INTO app.artifacts(content_hash,byte_count) VALUES (%s,%s) "
                    "ON CONFLICT DO NOTHING",
                    (h, len(content)),
                )
                cur.execute(
                    "INSERT INTO knowledge.memory_records(memory_id,memory_kind,project_id,"
                    "repository,actor,scope_kind,scope_key,commit_sha,subject_key,"
                    "summary_hash,confidence,verification_status,created_at) VALUES "
                    "(%s,'semantic',%s,%s,%s,%s,%s,%s,%s,%s,1,'supported',"
                    "'2026-01-01'::timestamptz+%s*interval '1 second')",
                    (
                        d["id"],
                        s.project_id,
                        s.repository,
                        d["actor"],
                        d["scope"],
                        d["commit"] or s.repository,
                        d["commit"],
                        f"{d['subject']}:{d['serial']}",
                        h,
                        d["serial"],
                    ),
                )
                cur.execute(
                    "INSERT INTO knowledge.memory_semantic VALUES (%s,%s,%s,%s)",
                    (d["id"], d["subject"][:199], "describes", d["object"]),
                )


def build(out):
    settings = environment(out)
    with closing(Engine(settings, ArtifactStore(settings.artifact_root))) as engine:
        _build(out, IndexService(settings, engine=engine))


def _build(out, service):
    started = time.monotonic()
    gen = service.create()
    dump(out / "generation.json", {"generation": str(gen)})
    with (out / "build-progress.jsonl").open("a", buffering=1) as log:
        n = 0
        while service.step(gen):
            n += 1
            if n % 20 == 0:
                print(
                    json.dumps(
                        {"processed": n, "time": time.time(), "seconds": time.monotonic() - started}
                    ),
                    file=log,
                )
    result = service.verify(gen)
    dump(out / "generation-manifest.json", result)
    with service.connect() as c:
        stats = c.execute(
            "SELECT sum(token_count) AS tokens FROM knowledge.memory_search_chunks "
            "WHERE generation_id=%s",
            (gen,),
        ).fetchone()
        sizes = c.execute(
            "SELECT relname,pg_total_relation_size(oid) bytes FROM pg_class WHERE "
            "relnamespace='knowledge'::regnamespace AND relname IN "
            "('memory_search_chunks','memory_search_documents','memory_term_postings',"
            "'memory_search_cosine') ORDER BY relname"
        ).fetchall()
    duration = time.monotonic() - started
    dump(
        out / "build.json",
        {
            "documents": result["eligible"],
            "chunks": result["chunks"],
            "elapsed_seconds": duration,
            "docs_per_second": result["eligible"] / duration,
            "tokens_per_second": float(stats["tokens"]) / duration,
            "client_peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "sizes": sizes,
            "logical_cpus": os.cpu_count(),
        },
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--count", required=True, choices=(256, 10000), type=int)
    p.add_argument("--resume", action="store_true")
    args = p.parse_args()
    out = args.out.resolve()
    if not args.resume:
        setup(out, args.count)
    build(out)
