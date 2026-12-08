"""Audit physical-generation ANN via exact cosine distances on verified, equal historical copies."""

import argparse
import json
import sys
import time
from pathlib import Path
from uuid import UUID


def run(out, comparison, result, sample):
    sys.path.insert(0, str(Path.cwd() / "eval/memory-experiment"))
    import psycopg
    from build import dump, environment, read, sha, source_digest
    from psycopg.types.json import Jsonb

    from mgar_v3.memory.hybrid import IndexService
    from mgar_v3.rag.bge import BGEClient

    result.mkdir(mode=0o700, parents=True, exist_ok=False)
    data = read(out / "build.json")
    if not data.get("verified_byte_equal") or not data.get("archive_generation"):
        raise ValueError("Independent oracle requires fully verified pointwise equal vectors")
    settings = environment(out)
    index = IndexService(settings)
    bge = BGEClient(settings)
    generation = UUID(data["generation"])
    base = UUID(data["archive_generation"])
    raw = (out / "cases.jsonl").read_bytes()
    if sha(raw) != read(out / "manifest.json")["cases_sha256"]:
        raise ValueError("Frozen inputs changed")
    dev = [q for line in raw.splitlines() if (q := json.loads(line))["split"] == "dev"]
    chosen = [dev[i * len(dev) // sample] for i in range(sample)]
    original = {}
    if (comparison / "raw.jsonl").is_file():
        original = {
            r["case"]: r
            for line in (comparison / "raw.jsonl").read_text().splitlines()
            if (r := json.loads(line))
        }
    rows = []
    digest = source_digest()
    with psycopg.connect(settings.database_url.get_secret_value()) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.execute("SET LOCAL statement_timeout='60s'")
        db.execute("SET LOCAL enable_nestloop=off")
        db.execute("SET LOCAL jit=off")
        count, distinct, matched = db.execute(
            "WITH allowed AS MATERIALIZED (SELECT d.memory_id FROM "
            "knowledge.memory_index_sources s "
            "JOIN knowledge.memory_search_documents d ON "
            "(d.memory_id,d.version)=(s.memory_id,s.version) "
            "WHERE s.namespace=%s AND d.generation_id=%s AND s.source_mode=ANY(%s) "
            "AND s.kind=ANY(%s)) SELECT count(*),count(DISTINCT a.memory_id),count(m.member) "
            "FROM allowed a LEFT JOIN experiment_capacity.members m ON m.member=a.memory_id",
            (Jsonb(index.namespace), generation, ["fixture", "unknown"], ["episodic", "semantic"]),
        ).fetchone()
        members = db.execute(
            "SELECT count(*) FROM experiment_capacity.members WHERE done"
        ).fetchone()[0]
        if not (count == distinct == matched == members == data["eligible"]):
            raise ValueError("The equivalence relation does not cover the entire authorized domain")
        with (result / "raw.jsonl").open("x", buffering=1) as stream:
            for q in chosen:
                vector = json.dumps(bge.encode_queries([q["query"]]).vectors[0])
                start = time.monotonic()
                # Each target vector was proven equal to its origin vector during materialization.
                # Compute every distinct origin chunk's exact PG cosine distance, then expand
                # identities before the exact ORDER BY and LIMIT. Duplicates compete individually.
                expected = db.execute(
                    "WITH distances AS MATERIALIZED (SELECT "
                    "memory_id,ordinal,embedding <=> %s::vector d "
                    "FROM knowledge.memory_search_chunks WHERE generation_id=%s) "
                    "SELECT m.member,s.ordinal,s.d FROM experiment_capacity.members "
                    "m JOIN distances s "
                    "ON s.memory_id=m.origin ORDER BY s.d,m.member,s.ordinal LIMIT 16",
                    (vector, base),
                ).fetchall()
                seconds = time.monotonic() - start
                true_ids = [(str(a), b) for a, b, _ in expected]
                prior = original.get(q["id"])
                if prior and [tuple(x) for x in prior["results"]["exact"]["chunks"]] != true_ids:
                    raise ValueError(
                        "Oracle does not match production exact in the measured sample"
                    )
                if prior:
                    actual = prior["results"]["ann"]["actual"]
                    returned = [tuple(v) for v in prior["results"]["ann"]["chunks"]]
                else:
                    response = index.search_engineering(
                        q["query"],
                        16,
                        mode="dense",
                        dense_path="ann",
                        candidate_k=16,
                        execution_mode="fixture",
                        include_unknown=True,
                        kinds=["episodic", "semantic"],
                        current_only=False,
                        commit=q["commit"],
                        evaluation_generation=generation,
                    )
                    if response["generation_id"] != str(generation):
                        raise ValueError("Generation drift")
                    actual = response["dense_path"]
                    returned = [tuple(v) for v in response["dense_chunk_ids"]]
                observed = db.execute(
                    "SELECT c.memory_id,c.ordinal,c.embedding <=> %s::vector FROM "
                    "unnest(%s::uuid[],%s::integer[]) k(id,ord) JOIN "
                    "knowledge.memory_search_chunks c "
                    "ON (c.memory_id,c.ordinal)=(k.id,k.ord) WHERE c.generation_id=%s",
                    (vector, [a for a, _ in returned], [b for _, b in returned], generation),
                ).fetchall()
                if len(observed) != len(returned):
                    raise ValueError("Missing measured vectors")
                row = dict(
                    case=q["id"],
                    actual=actual,
                    expected=true_ids,
                    returned=returned,
                    matched=len(set(true_ids) & set(returned)),
                    denominator=len(expected),
                    within_exact_boundary=sum(
                        float(v) <= float(expected[-1][2]) + 1e-7 for _, _, v in observed
                    ),
                    oracle_seconds=seconds,
                    checked_normal_exact=prior is not None,
                )
                rows.append(row)
                print(json.dumps(row), file=stream)
    native = [v for v in rows if v["actual"] == "ann"]
    dump(
        result / "oracle.json",
        dict(
            method="Exact origin distances, expanded to authorized target IDs before LIMIT",
            separate_from_runtime_exact=True,
            generation=str(generation),
            authorization_count=count,
            manifest=data["manifest"],
            source_digest=digest,
            stable_functional_source=source_digest() == digest,
            driver_sha256=sha(Path(__file__).read_bytes()),
            queries=len(rows),
            exact_matches_verified=sum(r["checked_normal_exact"] for r in rows),
            native_ann=len(native),
            matched=sum(r["matched"] for r in native),
            denominator=sum(r["denominator"] for r in native),
            within_exact_boundary=sum(r["within_exact_boundary"] for r in native),
            exact_distance_tolerance=1e-7,
            generative_calls=0,
        ),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("comparison", type=Path)
    p.add_argument("result", type=Path)
    p.add_argument("--sample", type=int, choices=range(1, 13), default=3)
    a = p.parse_args()
    run(a.directory.resolve(), a.comparison.resolve(), a.result.resolve(), a.sample)
