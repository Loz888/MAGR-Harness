"""Materialize and check historical-revision capacity fixtures in fresh isolated PG clones.

The large tiers exercise real PostgreSQL indexes at the stated row count. Each
additional revision explicitly reuses an unchanged BGE projection from a frozen
source. This does not measure the ingestion of distinct new document texts.
"""

import argparse
import hashlib
import json
import shutil
import time
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from build import dump, environment, read, source_digest
from psycopg import sql

from mgar_v3.coordination.engine import Engine
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.settings import Settings


def initialize(base, out, n):
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    template = read(base / "scope.json")["database"]
    # Validate both the database identity and the frozen measured base before cloning.
    environment(base)
    basebuild = read(base / "build.json")
    if basebuild["raw"] != 10000 or basebuild["eligible"] < 9900:
        raise ValueError("Expected verified 10K base")
    name = "mi2x_" + uuid4().hex
    with psycopg.connect(Settings().database_url.get_secret_value(), autocommit=True) as c:
        c.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(template)
            )
        )
    dump(out / "scope.json", dict(database=name, template=template))
    for f in ("cases.jsonl", "corpus.json"):
        shutil.copyfile(base / f, out / f)
    (out / "cas").symlink_to((base / "cas").resolve(), target_is_directory=True)
    manifest = read(base / "manifest.json")
    manifest.update(
        capacity_only=True,
        source_count=n,
        base_count=10000,
        source_digest=source_digest(),
        copied_from_generation=basebuild["generation"],
        historical_cross_version_search=True,
        independent_quality_gate=False,
        normal_ingestion=False,
        description="Frozen projections repeated across distinct synthetic historical commits",
    )
    dump(out / "manifest.json", manifest)
    s = environment(out)
    with psycopg.connect(s.database_url.get_secret_value()) as c:
        c.execute("CREATE SCHEMA experiment_capacity")
        c.execute(
            "CREATE TABLE experiment_capacity.seed AS SELECT row_number() OVER(ORDER BY "
            "m.memory_id)-1 AS i,"
            "m.memory_id origin FROM knowledge.memory_search_documents d JOIN "
            "knowledge.memory_records m USING(memory_id) "
            "WHERE d.generation_id=%s AND m.memory_kind='semantic' AND m.status='active'",
            (basebuild["generation"],),
        )
        c.execute("CREATE UNIQUE INDEX capacity_seed_i ON experiment_capacity.seed(i)")
        c.execute(
            "CREATE TABLE experiment_capacity.members(seq bigint PRIMARY KEY,member uuid UNIQUE "
            "NOT NULL,"
            "origin uuid NOT NULL,done boolean NOT NULL DEFAULT false)"
        )
        c.execute(
            "INSERT INTO experiment_capacity.members SELECT -row_number() OVER(ORDER BY memory_id),"
            "memory_id,memory_id,false FROM knowledge.memory_search_documents WHERE "
            "generation_id=%s",
            (basebuild["generation"],),
        )
        c.execute(
            sql.SQL(
                "CREATE INDEX capacity_origin_postings ON "
                "knowledge.memory_term_postings(memory_id) "
                "WHERE generation_id={}"
            ).format(sql.Literal(UUID(basebuild["generation"])))
        )
        c.execute(
            "CREATE INDEX capacity_pending ON experiment_capacity.members(seq) WHERE NOT done"
        )


def fill_sources(c, n, start):
    known = c.execute("SELECT count(*) FROM experiment_capacity.seed").fetchone()[0]
    existing = (
        c.execute(
            "SELECT coalesce(max(seq),-1) FROM experiment_capacity.members WHERE seq>=0"
        ).fetchone()[0]
        + 1
    )
    for lo in range(existing, n - 10000, 500):
        hi = min(lo + 500, n - 10000)
        with c.transaction():
            c.execute(
                "INSERT INTO experiment_capacity.members(seq,member,origin) "
                "SELECT j,md5('mi2-capacity-20261208:'||j)::uuid,s.origin FROM "
                "generate_series(%s,%s-1) AS j "
                "JOIN experiment_capacity.seed s ON s.i=(j %% %s)",
                (lo, hi, known),
            )
            c.execute(
                "INSERT INTO "
                "knowledge.memory_records(memory_id,memory_kind,project_id,repository,actor,"
                "scope_kind,scope_key,commit_sha,subject_key,summary_hash,"
                "confidence,verification_status) "
                "SELECT e.member,m.memory_kind,m.project_id,m.repository,m.actor,'commit',"
                "lpad(to_hex(900000+(e.seq/%s)),40,'0'),lpad(to_hex(900000+(e.seq/%s)),40,'0'),"
                "m.subject_key,m.summary_hash,m.confidence,m.verification_status FROM "
                "experiment_capacity.members e "
                "JOIN knowledge.memory_records m ON m.memory_id=e.origin WHERE e.seq>=%s AND "
                "e.seq<%s",
                (known, known, lo, hi),
            )
            c.execute(
                "INSERT INTO knowledge.memory_semantic SELECT "
                "e.member,d.subject,d.predicate,d.object_value "
                "FROM experiment_capacity.members e JOIN knowledge.memory_semantic d ON "
                "d.memory_id=e.origin "
                "WHERE e.seq>=%s AND e.seq<%s",
                (lo, hi),
            )
        if hi % 10000 == 0 or hi == n - 10000:
            yield {"stage": "sources", "total_raw": hi + 10000, "seconds": time.monotonic() - start}


def materialize(c, gen, base, start):
    while True:
        with c.transaction():
            batch = c.execute(
                "SELECT seq FROM experiment_capacity.members WHERE NOT done ORDER BY seq LIMIT 500"
            ).fetchall()
            if not batch:
                return
            bounds = (batch[0][0], batch[-1][0])
            c.execute(
                "INSERT INTO knowledge.memory_search_documents "
                "SELECT %s,e.member,d.version,d.raw_hash,d.projection_hash,d.chunk_hashes FROM "
                "experiment_capacity.members e JOIN knowledge.memory_search_documents d ON "
                "d.memory_id=e.origin "
                "AND d.generation_id=%s WHERE e.seq BETWEEN %s AND %s",
                (gen, base, *bounds),
            )
            c.execute(
                "INSERT INTO knowledge.memory_search_chunks "
                "SELECT "
                "%s,e.member,o.ordinal,o.start_char,o.body,o.content_hash,"
                "o.doc_length,o.token_count,o.embedding "
                "FROM experiment_capacity.members e JOIN knowledge.memory_search_chunks o ON "
                "o.memory_id=e.origin "
                "AND o.generation_id=%s WHERE e.seq BETWEEN %s AND %s",
                (gen, base, *bounds),
            )
            c.execute(
                "INSERT INTO knowledge.memory_term_postings "
                "SELECT %s,e.member,o.ordinal,o.term,o.tf FROM experiment_capacity.members e JOIN "
                "knowledge.memory_term_postings o ON o.memory_id=e.origin AND o.generation_id=%s "
                "WHERE e.seq BETWEEN %s AND %s",
                (gen, base, *bounds),
            )
            wrong = c.execute(
                "SELECT count(*) FROM experiment_capacity.members e JOIN "
                "knowledge.memory_search_chunks src "
                "ON src.generation_id=%s AND src.memory_id=e.origin LEFT JOIN "
                "knowledge.memory_search_chunks dst "
                "ON dst.generation_id=%s AND dst.memory_id=e.member AND src.ordinal=dst.ordinal "
                "WHERE "
                "e.seq BETWEEN %s AND %s AND "
                "(dst.content_hash,dst.start_char,dst.token_count,dst.embedding) "
                "IS DISTINCT FROM (src.content_hash,src.start_char,src.token_count,src.embedding)",
                (base, gen, *bounds),
            ).fetchone()[0]
            if wrong:
                raise ValueError("Copied projection verification failed")
            consumed = c.execute(
                "DELETE FROM knowledge.memory_index_inputs i USING experiment_capacity.members e "
                "WHERE i.memory_id=e.member AND i.generation_id=%s AND e.seq BETWEEN %s AND %s",
                (gen, *bounds),
            ).rowcount
            if consumed != len(batch):
                raise ValueError("Unexpected source input membership")
            c.execute(
                "UPDATE experiment_capacity.members SET done=true WHERE seq BETWEEN %s AND %s",
                bounds,
            )
        yield {
            "stage": "indexed",
            "last_seq": bounds[1],
            "rows": len(batch),
            "seconds": time.monotonic() - start,
        }


def verify(out, c, gen, base, n, start):
    # Stream a compact per-row inventory; keep server and driver memory bounded at 1M.
    with c.transaction():
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        expected = c.execute("SELECT count(*) FROM experiment_capacity.members").fetchone()[0]
        missing = c.execute(
            "SELECT EXISTS(SELECT 1 FROM experiment_capacity.members e LEFT JOIN "
            "knowledge.memory_search_documents d ON d.generation_id=%s AND d.memory_id=e.member "
            "WHERE NOT e.done OR d.memory_id IS NULL) OR EXISTS(SELECT 1 FROM "
            "knowledge.memory_search_documents d "
            "LEFT JOIN experiment_capacity.members e ON d.memory_id=e.member WHERE "
            "d.generation_id=%s "
            "AND e.member IS NULL)",
            (gen, gen),
        ).fetchone()[0]
        bytes_hash = hashlib.sha256()
        with c.cursor(name="verified_revisions") as cur:
            cur.execute(
                "SELECT memory_id,projection_hash FROM knowledge.memory_search_documents WHERE "
                "generation_id=%s "
                "ORDER BY memory_id",
                (gen,),
            )
            for key, digest in cur:
                bytes_hash.update(key.bytes + bytes.fromhex(digest))
        documents, chunks = c.execute(
            "SELECT (SELECT count(*) FROM knowledge.memory_search_documents WHERE "
            "generation_id=%s),(SELECT count(*) FROM knowledge.memory_search_chunks WHERE "
            "generation_id=%s)",
            (gen, gen),
        ).fetchone()
        if missing or documents != expected:
            raise ValueError("Coverage differs from initialized corpus")
        if c.execute("SELECT count(*) FROM knowledge.memory_records").fetchone()[0] != n:
            raise ValueError("Wrong raw row count")
        uniques = c.execute(
            "SELECT count(DISTINCT d.projection_hash),count(DISTINCT x.content_hash),"
            "count(DISTINCT md5(x.embedding::text)) FROM knowledge.memory_search_documents d "
            "JOIN knowledge.memory_search_chunks x USING(generation_id,memory_id) WHERE "
            "d.generation_id=%s",
            (base,),
        ).fetchone()
        sizes = c.execute(
            "SELECT relname,pg_total_relation_size(oid) FROM pg_class WHERE "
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
    dump(
        out / "build.json",
        dict(
            raw=n,
            eligible=documents,
            chunks=chunks,
            unique_projections=uniques[0],
            unique_chunk_bodies=uniques[1],
            distinct_vectors=uniques[2],
            new_encodes_cloned_revisions=0,
            generation=gen,
            archive_generation=base,
            manifest=bytes_hash.hexdigest(),
            relation_sizes=sizes,
            verified_byte_equal=True,
            normal_ingestion=False,
            active_pointer=False,
            seconds_this_attempt=time.monotonic() - start,
        ),
    )


def run(base_path, out, n, resume):
    if not resume:
        initialize(base_path, out, n)
    s = environment(out)
    base = UUID(read(out / "manifest.json")["copied_from_generation"])
    start = time.monotonic()
    with (
        (out / "build-progress.jsonl").open("a", buffering=1) as log,
        psycopg.connect(s.database_url.get_secret_value(), autocommit=True) as c,
    ):
        for row in fill_sources(c, n, start):
            print(json.dumps(row), file=log)
        engine = Engine(s, ArtifactStore(s.artifact_root))
        idx = IndexService(s, engine=engine)
        gen = idx.create()
        dump(out / "generation.json", dict(generation=gen))
        for row in materialize(c, gen, base, start):
            print(json.dumps(row), file=log)
        c.execute("ANALYZE")
        verify(out, c, gen, base, n, start)
        engine.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--size", type=int, choices=[100000, 1000000], required=True)
    p.add_argument("--resume", action="store_true")
    a = p.parse_args()
    run(a.base.resolve(), a.out.resolve(), a.size, a.resume)
