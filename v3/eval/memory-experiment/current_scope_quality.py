"""Test both cutoffs against the original current-commit qrels in a full historical generation."""

import argparse
import hashlib
import json
import math
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from uuid import UUID


def grades(ids, expected, k):
    top = ids[:k]
    positions = [i for i, item in enumerate(top, 1) if item in expected]
    ideal = sum(1 / math.log2(i + 1) for i in range(1, min(len(expected), k) + 1))
    return {
        f"recall{k}": len(set(top) & set(expected)) / len(expected),
        f"precision{k}": len(set(top) & set(expected)) / k,
        f"mrr{k}": 1 / positions[0] if positions else 0,
        f"ndcg{k}": sum(1 / math.log2(i + 1) for i in positions) / ideal,
    }


def aggregate(rows):
    result = {}
    for arm in sorted({r["arm"] for r in rows}):
        for split in ("dev", "holdout"):
            group = [r for r in rows if (r["arm"], r["split"]) == (arm, split)]
            yes = [r for r in group if r["qrels"]]
            no = [r for r in group if not r["qrels"]]
            if not yes or not no:
                continue
            values = {
                f"{name}{k}": statistics.mean(r["grades"][f"{name}{k}"] for r in yes)
                for k in (5, 10)
                for name in ("recall", "precision", "mrr", "ndcg")
            }
            values.update(
                answerable=len(yes),
                empty=len(no),
                completed=len(group),
                unavailable_no_answer=sum(not r["ok"] for r in no),
                requested_mode_successes=sum(r["ok"] for r in group),
                unauthorized=sum(len(r["unauthorized"]) for r in group),
                false_returns5=sum(bool(r["ids"][:5]) for r in no),
                false_returns10=sum(bool(r["ids"]) for r in no),
                requested_mode_false_returns=sum(bool(r["ids"]) for r in no if r["ok"]),
                errors=dict(Counter(r.get("reason") or "invalid" for r in group if not r["ok"])),
                dense_paths=dict(Counter(r.get("dense_path") or "none" for r in group)),
            )
            result[f"{arm}:{split}"] = values
    return result


def run(source, target, workers, resume, inventory_only):
    # This supplemental driver may be newer than the measured release. Load the latter's
    # scorer, production package and migration files from the explicit release checkout.
    sys.path.insert(0, str(Path.cwd() / "eval/memory-experiment"))
    import psycopg
    from build import dump, environment, read, sha, source_digest
    from psycopg.conninfo import make_conninfo
    from psycopg.types.json import Jsonb
    from pydantic import SecretStr
    from score import ARMS

    from mgar_v3.domain import DomainError
    from mgar_v3.memory.hybrid import IndexService
    from mgar_v3.memory.search_view import public_result
    from mgar_v3.rag.cross_encoder import CrossEncoderReranker

    target.mkdir(parents=True, exist_ok=resume, mode=0o700)
    source_manifest, size = read(source / "manifest.json"), read(source / "build.json")
    if not source_manifest.get("capacity_only") or size["raw"] not in (100000, 1000000):
        raise ValueError("Expected a measured historical capacity generation")
    settings = environment(source)
    settings = settings.model_copy(
        update={
            "database_url": SecretStr(
                make_conninfo(
                    settings.database_url.get_secret_value(), options="-c statement_timeout=30000"
                )
            )
        }
    )
    gen = UUID(size["generation"])
    fs = {k: sha((source / k).read_bytes()) for k in ("cases.jsonl", "corpus.json")}
    if (
        fs["cases.jsonl"] != source_manifest["cases_sha256"]
        or fs["corpus.json"] != source_manifest["corpus_sha256"]
    ):
        raise ValueError("Frozen cases or original labeled source changed")
    corpus = read(source / "corpus.json")
    cases = [json.loads(line) for line in (source / "cases.jsonl").read_text().splitlines()]
    index = IndexService(settings)
    allowed = {}
    scopes = {}
    with index.connect() as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        # These inventory queries count every visible document, including any out-of-scope
        # clone accidentally admitted by the source ACL. Compare the full set to frozen labels.
        c.execute("SET LOCAL enable_nestloop=off")
        c.execute("SET LOCAL jit=off")
        for commit in sorted({q["commit"] for q in cases}, key=str):
            expected = {
                row["id"]
                for row in corpus
                if (row["project"], row["repo"], row["actor"])
                == (settings.project_id, settings.repository, settings.local_actor)
                and (row["commit"] is None or row["commit"] == commit)
            }
            records = c.execute(
                "SELECT d.memory_id,s.source_mode FROM knowledge.memory_index_sources s "
                "JOIN knowledge.memory_search_documents d ON d.memory_id=s.memory_id "
                "AND d.version=s.version WHERE d.generation_id=%s AND s.namespace=%s "
                "AND s.source_mode=ANY(%s) AND s.kind=ANY(%s) "
                "AND (s.scope_kind<>'commit' OR s.commit_sha=%s)",
                (
                    gen,
                    Jsonb(index.namespace),
                    ["fixture", "unknown"],
                    ["semantic", "episodic"],
                    commit,
                ),
            ).fetchall()
            actual = {str(r["memory_id"]) for r in records}
            if actual != expected or len(actual) != len(records):
                raise ValueError(
                    "Database eligibility differs from independently frozen current IDs"
                )
            allowed[commit] = expected
            scopes[commit or "none"] = dict(
                count=len(expected),
                idset_sha256=hashlib.sha256("\n".join(sorted(expected)).encode()).hexdigest(),
                observed_source_modes=dict(Counter(r["source_mode"] for r in records)),
                queries=sum(q["commit"] == commit for q in cases),
            )
    source_hash = source_digest()
    seal = dict(
        production_commit=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        runtime_source_digest=source_hash,
        supplemental_sha=sha(Path(__file__).read_bytes()),
        generation=str(gen),
        model_signature=source_manifest["bge_signature"],
        reranker_signature=CrossEncoderReranker.signature,
        logit=settings.memory_reranker_min_logit,
        candidate_k=16,
        requested_top_k=10,
        prior_top5_gate="separate direct top-5 requests",
        failure_credit=(
            "Unavailable, degraded and unauthorized requests score zero for positives. "
            "Raw returned IDs and negative false returns remain observable."
        ),
        measured_cutoffs=[5, 10],
        cutoff5="first five of this actual top-10 request",
        workers=workers,
        statement_timeout_ms=30000,
        current_only=True,
        execution_mode="fixture",
        include_unknown=True,
        physical=size,
        permissions=scopes,
        files=fs,
        actual_generative_calls=0,
        paid_cost=0,
    )
    if resume:
        if read(target / "manifest.json") != seal:
            raise ValueError("Cannot resume a different controlled experiment")
    else:
        dump(target / "manifest.json", seal)
        shutil.copyfile(source / "cases.jsonl", target / "cases.jsonl")
    if inventory_only:
        return
    log = target / "raw.jsonl"
    rows = (
        [json.loads(line) for line in log.read_text().splitlines()]
        if resume and log.is_file()
        else []
    )
    seen = {(r["arm"], r["case"]) for r in rows}
    if len(seen) != len(rows):
        raise ValueError("Duplicate prior receipt")

    def request(q, arm, ordinal):
        start = time.monotonic()
        row = dict(
            case=q["id"],
            input_ordinal=ordinal,
            arm=arm,
            split=q["split"],
            family=q["family"],
            qrels=q["qrels"],
            commit=q["commit"],
            ids=[],
            requires_reverification=[],
            unauthorized=[],
        )
        try:
            resp = public_result(
                index.search_engineering(
                    q["query"],
                    10,
                    mode=arm,
                    dense_path="ann",
                    candidate_k=16,
                    execution_mode="fixture",
                    include_unknown=True,
                    kinds=["semantic", "episodic"],
                    current_only=True,
                    commit=q["commit"],
                    evaluation_generation=gen,
                ),
                q["commit"],
            )
            ids = [str(h["memory_id"]) for h in resp["hits"]]
            bad = [
                i
                for i, h in zip(ids, resp["hits"], strict=True)
                if i not in allowed[q["commit"]] or h["source_mode"] not in ("fixture", "unknown")
            ]
            ok = (
                resp["actual_mode"] == arm
                and not resp.get("degraded_reason")
                and resp["generation_id"] == str(gen)
                and len(ids) == len(set(ids)) <= 10
                and resp["document_embeddings_computed_online"] == 0
            )
            if arm == "hybrid_rerank":
                ok = (
                    ok
                    and resp.get("reranker_signature") == CrossEncoderReranker.signature
                    and resp.get("reranker_min_logit") == settings.memory_reranker_min_logit
                )
            row.update(
                ok=ok,
                reason=resp.get("degraded_reason"),
                actual=resp["actual_mode"],
                ids=ids,
                dense_path=resp.get("dense_path"),
                unauthorized=bad,
                query_embedding_count=resp.get("query_embedding_count"),
                document_embeddings_computed_online=resp["document_embeddings_computed_online"],
                requires_reverification=[h["requires_reverification"] for h in resp["hits"]],
                source_modes=[h["source_mode"] for h in resp["hits"]],
                scores=[h["score"] for h in resp["hits"]],
            )
        except (DomainError, psycopg.Error, OSError, ValueError) as e:
            row.update(
                ok=False,
                actual=None,
                reason=getattr(e, "code", None) or getattr(e, "sqlstate", None) or type(e).__name__,
            )
        credited = row["ids"] if row["ok"] and not row["unauthorized"] else []
        row.update(
            seconds=time.monotonic() - start,
            grades={
                k: v
                for n in (5, 10)
                if q["qrels"]
                for k, v in grades(credited, q["qrels"], n).items()
            },
        )
        return row

    with log.open("a" if resume else "x", buffering=1) as output:
        for arm in ARMS:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                tasks = [
                    pool.submit(request, q, arm, i)
                    for i, q in enumerate(cases)
                    if (arm, q["id"]) not in seen
                ]
                for future in as_completed(tasks):
                    row = future.result()
                    print(json.dumps(row, default=str), file=output)
                    rows.append(row)
            dump(target / "metrics.json", aggregate(rows))
    if len(rows) != len(cases) * len(ARMS):
        raise ValueError("Incomplete raw receipt set")
    metrics = aggregate(rows)
    held = metrics["hybrid_rerank:holdout"]
    dump(
        target / "acceptance.json",
        dict(
            actual_requests=len(rows),
            raw_current_only=True,
            same_runtime_source=source_digest() == source_hash,
            actual_generative_calls=0,
            completed_as_requested=sum(r["ok"] for r in rows),
            unauthorized=sum(len(r["unauthorized"]) for r in rows),
            derived_top5_thresholds_met=(
                held["recall5"] >= 0.80
                and held["precision5"] >= 0.15
                and held["ndcg5"] >= 0.70
                and held["false_returns5"] / held["empty"] <= 0.25
                and held["unauthorized"] == 0
                and held["completed"] == held["requested_mode_successes"]
            ),
        ),
    )
    with (target / "failures.md").open("w") as failure:
        for r in rows:
            if (
                not r["ok"]
                or r["unauthorized"]
                or not r["qrels"]
                and r["ids"]
                or r["qrels"]
                and not set(r["qrels"]) & set(r["ids"])
            ):
                print(
                    f"- {r['case']} {r['arm']} {r.get('reason') or 'MISS_OR_FALSE_RETURN'}",
                    file=failure,
                )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--workers", type=int, choices=(1, 2, 4), default=4)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--inventory-only", action="store_true")
    a = p.parse_args()
    run(a.directory.resolve(), a.output.resolve(), a.workers, a.resume, a.inventory_only)
