"""Run an independent top-10 request for every originally frozen query and retrieval mode."""

import argparse
import json
import math
import shutil
import subprocess
import sys
import time
from pathlib import Path


def scores(hits, expected, k):
    found = [rank for rank, id_ in enumerate(hits, 1) if id_ in expected]
    ideal = sum(1 / math.log2(rank + 1) for rank in range(1, min(k, len(expected)) + 1))
    return {
        "recall10": len(found) / len(expected) if expected else None,
        "precision10": len(found) / k if expected else None,
        "mrr10": 1 / found[0] if found else 0,
        "ndcg10": sum(1 / math.log2(rank + 1) for rank in found) / ideal if ideal else None,
    }


def measure(source, out):
    # All production and ranking code must be imported from this frozen revision.
    sys.path.insert(0, str(Path.cwd() / "eval/memory-experiment"))
    import psycopg
    from build import dump, environment, read, sha, source_digest
    from score import ARMS

    from mgar_v3.domain import DomainError
    from mgar_v3.memory.hybrid import IndexService
    from mgar_v3.memory.search_view import public_result
    from mgar_v3.rag.cross_encoder import CrossEncoderReranker

    out.mkdir(parents=True, mode=0o700, exist_ok=False)
    original = read(source / "manifest.json")
    generation = read(source / "generation.json")["generation"]
    for file, key in (("cases.jsonl", "cases_sha256"), ("corpus.json", "corpus_sha256")):
        if sha((source / file).read_bytes()) != original[key]:
            raise ValueError("Frozen source changed")
    shutil.copyfile(source / "cases.jsonl", out / "cases.jsonl")
    settings = environment(source)
    index = IndexService(settings)
    digest = source_digest()
    dump(
        out / "manifest.json",
        dict(
            production_commit=subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip(),
            sample_sha=original["cases_sha256"],
            corpus_sha=original["corpus_sha256"],
            runner_sha=sha(Path(__file__).read_bytes()),
            runtime_source_digest=digest,
            generation=generation,
            top_k=10,
            candidate_k=16,
            reranker_min_logit=settings.memory_reranker_min_logit,
            bge_signature=original["bge_signature"],
            reranker_signature=CrossEncoderReranker.signature,
            generative_calls=0,
            paid_cost=0,
        ),
    )
    cases = [json.loads(line) for line in (source / "cases.jsonl").read_text().splitlines()]
    docs = {r["id"]: r for r in read(source / "corpus.json")}
    totals = {}
    failures = []
    with (out / "raw.jsonl").open("x", buffering=1) as raw:
        for arm in ARMS:
            rows = []
            for q in cases:
                start = time.monotonic()
                row = dict(
                    case=q["id"], family=q["family"], split=q["split"], arm=arm, qrels=q["qrels"]
                )
                ids = []
                try:
                    response = index.search_engineering(
                        q["query"],
                        10,
                        mode=arm,
                        dense_path="ann",
                        execution_mode="fixture",
                        include_unknown=True,
                        candidate_k=16,
                        kinds=["semantic", "episodic"],
                        commit=q["commit"],
                        current_only=True,
                    )
                    response = public_result(response, q["commit"])
                    ids = [str(h["memory_id"]) for h in response["hits"]]
                    leaked = []
                    for id_, h in zip(ids, response["hits"], strict=True):
                        doc = docs.get(id_, {})
                        if (
                            (doc.get("project"), doc.get("repo"), doc.get("actor"))
                            != (settings.project_id, settings.repository, settings.local_actor)
                            or (doc.get("commit") and doc["commit"] != q["commit"])
                            or h.get("source_mode") not in {"fixture", "unknown"}
                        ):
                            leaked.append(id_)
                    valid = (
                        response["actual_mode"] == arm
                        and not response.get("degraded_reason")
                        and generation == response["generation_id"]
                        and response["document_embeddings_computed_online"] == 0
                        and len(ids) <= 10
                    )
                    if arm == "hybrid_rerank":
                        valid = (
                            valid
                            and response["reranker_signature"] == CrossEncoderReranker.signature
                            and response["reranker_min_logit"] == settings.memory_reranker_min_logit
                        )
                    row.update(
                        ok=valid,
                        actual=response["actual_mode"],
                        reason=response.get("degraded_reason"),
                        unauthorized=leaked,
                        hits=response["hits"],
                        dense_path=response["dense_path"],
                    )
                except (DomainError, psycopg.Error, OSError, ValueError) as err:
                    row.update(
                        ok=False,
                        reason=getattr(err, "code", None)
                        or getattr(err, "sqlstate", None)
                        or type(err).__name__,
                        unauthorized=[],
                        hits=[],
                    )
                row.update(
                    seconds=time.monotonic() - start, ids=ids, metrics=scores(ids, q["qrels"], 10)
                )
                print(json.dumps(row, default=str), file=raw)
                rows.append(row)
                if (
                    not row["ok"]
                    or row["unauthorized"]
                    or (q["qrels"] and not set(ids) & set(q["qrels"]))
                    or (not q["qrels"] and ids)
                ):
                    failures.append((q["id"], arm, row.get("reason") or "MISS_OR_FALSE_RETURN"))
            for split in ("dev", "holdout"):
                subset = [r for r in rows if r["split"] == split]
                positive = [r for r in subset if r["qrels"]]
                negative = [r for r in subset if not r["qrels"]]
                totals[arm + ":" + split] = {
                    **{
                        metric: sum(r["metrics"][metric] for r in positive) / len(positive)
                        for metric in ("recall10", "precision10", "mrr10", "ndcg10")
                    },
                    "positive": len(positive),
                    "empty": len(negative),
                    "false_returns": sum(bool(r["ids"]) for r in negative),
                    "unauthorized": sum(len(r["unauthorized"]) for r in subset),
                    "ok": sum(r["ok"] for r in subset),
                    "queries": len(subset),
                    "max_returned": max(len(r["ids"]) for r in subset),
                }
            dump(out / "metrics.json", totals)
    dump(
        out / "acceptance.json",
        {
            "source_stable": source_digest() == digest,
            "actual_requests": len(ARMS) * len(cases),
            "completed_as_requested": sum(m["ok"] for m in totals.values()),
            "primary_top5_gate": "separate unchanged experiment",
            "generative_calls": 0,
        },
    )
    (out / "failures.md").write_text("\n".join(f"- {q} {a} {why}" for q, a, why in failures) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("out", type=Path)
    a = p.parse_args()
    measure(a.directory.resolve(), a.out.resolve())
