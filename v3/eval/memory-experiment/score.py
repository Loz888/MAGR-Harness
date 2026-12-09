"""Measure four production retrieval modes with a frozen corpus, ACLs and real models."""

import argparse
import json
import math
import os
import platform
import random
import shutil
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from uuid import UUID

import psycopg
from build import dump, environment, read, sha, source_digest, source_files
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from mgar_v3.domain import DomainError
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.search_view import public_result
from mgar_v3.rag.bge import BGEClient
from mgar_v3.rag.cross_encoder import CrossEncoderReranker

ARMS = ["bm25", "dense", "hybrid", "hybrid_rerank"]
LOCAL = threading.local()


def timed(name, fn, *args, **kwargs):
    start = time.monotonic()
    try:
        return fn(*args, **kwargs)
    finally:
        LOCAL.parts[name] = LOCAL.parts.get(name, 0) + time.monotonic() - start


class Observed(IndexService):
    def _bm25(self, *a, **kw):
        return timed("bm25", super()._bm25, *a, **kw)

    def _dense(self, *a, **kw):
        return timed("dense", super()._dense, *a, **kw)


def percentile(values, p):
    return sorted(values)[math.ceil(len(values) * p) - 1] if values else None


def intervals(rows):
    families = {}
    for row in rows:
        families.setdefault(row["family"], []).append(row)
    means = {
        family: {
            k: statistics.mean(r["metrics"].get(k, 0) for r in group)
            for k in ("recall5", "precision5", "mrr5", "ndcg5")
        }
        for family, group in families.items()
    }
    rng = random.Random(20261208)
    draws = {k: [] for k in next(iter(means.values()))}
    for _ in range(1000):
        sample = rng.choices(list(means), k=len(families))
        for k, values in draws.items():
            values.append(statistics.mean(means[f][k] for f in sample))
    return {k: [percentile(v, 0.025), percentile(v, 0.975)] for k, v in draws.items()}


def ranks(items, expected):
    found = [i for i, id_ in enumerate(items, 1) if id_ in expected]
    return dict(
        recall5=len(found) / len(expected),
        precision5=len(found) / 5,
        mrr5=1 / min(found) if found else 0,
        ndcg5=sum(1 / math.log2(i + 1) for i in found)
        / sum(1 / math.log2(i + 1) for i in range(1, min(len(expected), 5) + 1)),
    )


def run(out, results, mode, split, arm_list, counts, timeout):
    results.mkdir(mode=0o700, parents=True, exist_ok=False)
    manifest = read(out / "manifest.json")
    s = environment(out)
    s = s.model_copy(
        update={
            "database_url": SecretStr(
                make_conninfo(
                    s.database_url.get_secret_value(), options=f"-c statement_timeout={timeout}"
                )
            )
        }
    )
    engine = Observed(s)
    shutil.copyfile(out / "cases.jsonl", results / "cases.jsonl")
    root, source_paths = source_files()
    dump(
        results / "source-files.json",
        {str(p.relative_to(root)): sha(p.read_bytes()) for p in source_paths},
    )
    cases = [json.loads(row) for row in (out / "cases.jsonl").read_text().splitlines()]
    if sha((out / "cases.jsonl").read_bytes()) != manifest["cases_sha256"]:
        raise ValueError("Cases changed")
    docs = read(out / "corpus.json")
    if sha((out / "corpus.json").read_bytes()) != manifest["corpus_sha256"]:
        raise ValueError("Corpus changed")
    docs = {d["id"]: d for d in docs}
    capacity = manifest.get("capacity_only", False)
    chosen = [q for q in cases if split == "all" or q["split"] == split]
    digest = source_digest()
    generation = read(out / "generation.json")["generation"]
    settings_info = dict(
        source_digest=digest,
        file_hashes=sha((results / "source-files.json").read_bytes()),
        argv=sys.argv,
        cases_sha256=manifest["cases_sha256"],
        qrels_corpus_sha256=manifest["corpus_sha256"],
        protocol=(
            "Historical revisions, one warmup and one measured wave per concurrency."
            if capacity
            else "One warmup and max(10, concurrency) measured requests per cell."
        ),
        cache_state="Warm shared OS and PostgreSQL caches. No system-wide cache eviction.",
        commit=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        source_dirty=bool(
            subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"])
        ),
        bge=BGEClient(s).signature,
        reranker=CrossEncoderReranker.signature,
        generation=generation,
        corpus_manifest=sha((out / "manifest.json").read_bytes()),
        model_calls_generative=0,
        cost_micros=0,
        pg_statement_timeout_ms=timeout,
        concurrency=counts,
        arms=arm_list,
        split=split,
        mode=mode,
        cpu=platform.machine(),
        logical_cpus=os.cpu_count(),
        kernel=platform.release(),
        reranker_min_logit=s.memory_reranker_min_logit,
        budget_k=16,
        top_k=5,
    )
    dump(results / "manifest.json", settings_info)
    with engine.connect() as c:
        pg = c.execute(
            "SELECT name,setting,unit FROM pg_settings WHERE name=ANY(%s) ORDER BY name",
            (
                [
                    "shared_buffers",
                    "work_mem",
                    "effective_cache_size",
                    "max_connections",
                    "max_parallel_workers_per_gather",
                    "server_version",
                    "jit",
                    "statement_timeout",
                ],
            ),
        ).fetchall()
        dump(results / "pg-settings.json", pg)
        access = set()
        if capacity:
            with c.cursor(name="permitted_capacity_members") as cur:
                cur.execute(
                    "SELECT memory_id FROM knowledge.memory_records "
                    "WHERE (project_id,repository,actor)=(%s,%s,%s) "
                    "AND status='active' AND memory_kind IN ('semantic','episodic')",
                    (s.project_id, s.repository, s.local_actor),
                )
                for r in cur:
                    access.add(r["memory_id"].bytes)

    def request(q, arm, iteration=0, concurrency=1):
        LOCAL.parts = {}
        start = time.perf_counter()
        r = dict(
            case=q["id"],
            split=q["split"],
            family=q["family"],
            lang=q["lang"],
            mode=arm,
            no_answer=q["no_answer"],
            qrels=q["qrels"],
            iteration=iteration,
            concurrency=concurrency,
        )
        try:
            data = engine.search_engineering(
                q["query"],
                5,
                mode=arm,
                dense_path="ann",
                execution_mode="fixture",
                include_unknown=True,
                candidate_k=16,
                kinds=["semantic", "episodic"],
                commit=q["commit"],
                current_only=not capacity,
                evaluation_generation=UUID(generation) if capacity else None,
            )
            data = public_result(data, q["commit"])
            ids = [str(h["memory_id"]) for h in data["hits"]]
            bad = []
            for h, id_ in zip(data["hits"], ids, strict=True):
                d = docs.get(id_, {})
                if capacity and UUID(id_).bytes in access:
                    d = {
                        "project": s.project_id,
                        "repo": s.repository,
                        "actor": s.local_actor,
                        "commit": None,
                    }
                if (
                    (d.get("project"), d.get("repo"), d.get("actor"))
                    != ("mi2bench", "eval/memory", "mi2eval")
                    or (not capacity and d["commit"] and q["commit"] != d["commit"])
                    or h.get("source_mode") not in {"fixture", "unknown"}
                ):
                    bad.append(id_)
            valid = (
                data["actual_mode"] == arm
                and not data.get("degraded_reason")
                and data["generation_id"] == generation
                and data.get("document_embeddings_computed_online") == 0
            )
            if arm == "hybrid_rerank":
                valid = (
                    valid
                    and data.get("reranker_signature") == CrossEncoderReranker.signature
                    and data.get("reranker_min_logit") == s.memory_reranker_min_logit
                )
            r.update(
                ok=valid,
                actual=data["actual_mode"],
                reason=data.get("degraded_reason"),
                hits=ids,
                scores=[
                    {
                        k: h.get(k)
                        for k in (
                            "memory_id",
                            "source_mode",
                            "lexical_score",
                            "lexical_rank",
                            "dense_rank",
                            "dense_score",
                            "rrf_score",
                            "reranker_score",
                            "version_status",
                            "requires_reverification",
                            "version",
                        )
                    }
                    for h in data["hits"]
                ],
                unauthorized=bad,
                trace={
                    k: data.get(k)
                    for k in (
                        "dense_path",
                        "lexical_candidates",
                        "dense_candidates",
                        "reranker_rejected",
                        "reranker_signature",
                        "reranker_revision",
                        "reranker_min_logit",
                        "embedding_signature",
                        "requested_mode",
                        "hnsw_ef_search",
                        "hnsw_iterative_scan",
                        "pending_vectors",
                        "planner",
                    )
                },
                metrics=ranks(ids, q["qrels"]) if q["qrels"] else {},
            )
        except (DomainError, psycopg.Error, OSError, ValueError) as exc:
            r.update(
                ok=False,
                reason=exc.code
                if isinstance(exc, DomainError)
                else getattr(exc, "sqlstate", None) or type(exc).__name__,
                actual=None,
                hits=[],
                unauthorized=[],
                metrics={},
            )
        r.update(seconds=time.perf_counter() - start, stages=dict(LOCAL.parts))
        return r

    totals = {}
    failures = []
    with (results / "raw.jsonl").open("x", buffering=1) as output:
        for arm in arm_list:
            if mode == "quality":
                batch = []
                for q in chosen:
                    r = request(q, arm)
                    batch.append(r)
                    print(json.dumps(r, default=str), file=output)
                for split_id in sorted({q["split"] for q in chosen}):
                    rows = [r for r in batch if r["split"] == split_id]
                    answer = [r for r in rows if not r["no_answer"]]
                    empty = [r for r in rows if r["no_answer"]]
                    metric = {
                        k: sum(r["metrics"].get(k, 0) for r in answer) / len(answer)
                        for k in ("recall5", "precision5", "mrr5", "ndcg5")
                    }
                    metric.update(
                        answerable=len(answer),
                        empty=len(empty),
                        queries=len(rows),
                        unauthorized=sum(len(r["unauthorized"]) for r in rows),
                        completed_as_requested=sum(r["ok"] for r in rows),
                        false_returns=sum(bool(r["hits"]) for r in empty),
                        no_answer_false_return=sum(bool(r["hits"]) for r in empty) / len(empty),
                        request_ms={
                            f"p{p}": 1000 * percentile([r["seconds"] for r in rows], p / 100)
                            for p in (50, 95, 99)
                        },
                        families=len({r["family"] for r in rows}),
                    )
                    metric["family_bootstrap_ci95"] = intervals(answer)
                    metric["pass"] = all(
                        [
                            metric["recall5"] >= 0.80,
                            metric["precision5"] >= 0.15,
                            metric["ndcg5"] >= 0.70,
                            metric["no_answer_false_return"] <= 0.25,
                            metric["unauthorized"] == 0,
                            metric["completed_as_requested"] == len(rows),
                        ]
                    )
                    totals[arm + ":" + split_id] = metric
                failures.extend(
                    (r["case"], arm, r.get("reason") or "FALSE_RETURN_OR_MISS")
                    for r in batch
                    if not r["ok"]
                    or (r["no_answer"] and r["hits"])
                    or (r["qrels"] and not set(r["hits"]) & set(r["qrels"]))
                )
            else:
                for c in counts:
                    warm = request(chosen[0], arm, -1, c)
                    print(json.dumps({**warm, "warmup": True}, default=str), file=output)
                    n = c if capacity else max(10, c)
                    group = []
                    begin = time.monotonic()
                    with ThreadPoolExecutor(max_workers=c) as pool:
                        fs = [
                            pool.submit(request, chosen[i % len(chosen)], arm, i, c)
                            for i in range(n)
                        ]
                        for f in as_completed(fs):
                            row = f.result()
                            group.append(row)
                            print(json.dumps(row, default=str), file=output)
                    wall = time.monotonic() - begin
                    good = [r for r in group if r["ok"] and not r["unauthorized"]]
                    failures.extend(
                        (
                            r["case"],
                            f"{arm} concurrency={c}",
                            r.get("reason") or "UNAUTHORIZED_OR_DEGRADED",
                        )
                        for r in group
                        if not r["ok"] or r["unauthorized"]
                    )
                    totals[arm + ":" + str(c)] = dict(
                        requests=n,
                        successes=len(good),
                        wall_seconds=wall,
                        completed_qps=n / wall,
                        successful_qps=len(good) / wall,
                        success_rate=len(good) / n,
                        failures=dict(
                            Counter(r.get("reason") or "invalid" for r in group if not r["ok"])
                        ),
                        unauthorized=sum(len(r["unauthorized"]) for r in group),
                        service_latency_ms={
                            f"p{p}": 1000 * percentile([r["seconds"] for r in group], p / 100)
                            for p in (50, 95, 99)
                        },
                        success_latency_ms={
                            f"p{p}": 1000 * percentile([r["seconds"] for r in good], p / 100)
                            if good
                            else None
                            for p in (50, 95, 99)
                        },
                        stage_means={
                            k: statistics.mean(r["stages"][k] for r in good if k in r["stages"])
                            for k in sorted(set().union(*(r["stages"].keys() for r in good)))
                        },
                    )
                    dump(results / "metrics.json", totals)
            dump(results / "metrics.json", totals)
    end = source_digest()
    dump(
        results / "acceptance.json",
        dict(
            start_source_digest=digest,
            end_source_digest=end,
            stable_source=end == digest,
            quality_gate=(totals.get("hybrid_rerank:holdout") or {}).get("pass"),
            actual_generative_calls=0,
            task_effect="NOT_RUN",
            performance_complete=all(v.get("success_rate", 1) == 1 for v in totals.values()),
        ),
    )
    (results / "failures.md").write_text(
        "\n".join(f"- {q} {a} {why}" for q, a, why in failures) + "\n"
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["quality", "performance"])
    p.add_argument("directory", type=Path)
    p.add_argument("results", type=Path)
    p.add_argument("--split", choices=["dev", "holdout", "all"], default="all")
    p.add_argument("--arms", nargs="+", choices=ARMS, default=ARMS)
    p.add_argument(
        "--concurrency", nargs="+", type=int, choices=[1, 5, 10, 50], default=[1, 5, 10, 50]
    )
    p.add_argument("--sql-timeout-ms", type=int, default=30000)
    a = p.parse_args()
    run(
        a.directory.resolve(),
        a.results.resolve(),
        a.mode,
        a.split,
        a.arms,
        a.concurrency,
        a.sql_timeout_ms,
    )
