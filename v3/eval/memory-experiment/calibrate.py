"""Calibrate six registered cutoffs on development cases and real RRF candidates."""

import argparse
import json
from pathlib import Path

from build import dump, environment, read, source_digest
from score import ranks

from mgar_v3.memory.hybrid import IndexService
from mgar_v3.rag.cross_encoder import CrossEncoderReranker

GRID = (0, -0.5, -1, -1.5, -2, -2.5)


def run(directory, output):
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    questions = [json.loads(x) for x in (directory / "cases.jsonl").read_text().splitlines()]
    dev = [q for q in questions if q["split"] == "dev"]
    s = environment(directory)
    index = IndexService(s)
    ranker = CrossEncoderReranker(s)
    manifest = read(directory / "manifest.json")
    dump(
        output / "manifest.json",
        dict(
            source_digest=source_digest(),
            grid=GRID,
            partition="dev",
            qrels=manifest["cases_sha256"],
            reranker=ranker.signature,
            selection="Highest cutoff meeting all four fixed metrics, otherwise failure",
        ),
    )
    rows = []
    with (output / "raw.jsonl").open("x", buffering=1) as f:
        for q in dev:
            raw = index.search_engineering(
                q["query"],
                16,
                mode="hybrid",
                kinds=["semantic", "episodic"],
                candidate_k=16,
                execution_mode="fixture",
                include_unknown=True,
                commit=q["commit"],
            )
            if raw["actual_mode"] != "hybrid":
                raise ValueError("Hybrid retrieval degraded")
            hits = raw["hits"]
            scores = ranker.rerank(q["query"], [h["snippet"] for h in hits])
            ordered = sorted(
                zip(hits, scores, strict=True),
                key=lambda pair: (-pair[1], -pair[0]["rrf_score"], pair[0]["memory_id"]),
            )
            row = {
                "id": q["id"],
                "qrels": q["qrels"],
                "scores": [(str(h["memory_id"]), float(s)) for h, s in ordered],
            }
            rows.append(row)
            print(json.dumps(row), file=f)
    out = {}
    selected = None
    for cut in GRID:
        metrics = []
        empty = []
        for r in rows:
            ids = [key for key, val in r["scores"] if val >= cut][:5]
            if r["qrels"]:
                metrics.append(ranks(ids, r["qrels"]))
            else:
                empty.append(bool(ids))
        means = {k: sum(v[k] for v in metrics) / len(metrics) for k in metrics[0]}
        means["no_answer_rate"] = sum(empty) / len(empty)
        means["empty_count"] = len(empty)
        ok = (
            means["recall5"] >= 0.8
            and means["ndcg5"] >= 0.70
            and means["precision5"] >= 0.15
            and means["no_answer_rate"] <= 0.25
        )
        out[str(cut)] = {**means, "pass": ok}
        if selected is None and ok:
            selected = cut
    dump(output / "metrics.json", dict(metrics=out, selected=selected))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("out", type=Path)
    a = p.parse_args()
    run(a.directory.resolve(), a.out.resolve())
