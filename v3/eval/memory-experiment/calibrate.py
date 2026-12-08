"""Calibrate six registered cutoffs on development cases and real RRF candidates."""

import argparse
import json
from pathlib import Path
from uuid import UUID

from build import dump, environment, read, sha, source_digest
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from score import ranks

from mgar_v3.memory.hybrid import IndexService
from mgar_v3.rag.cross_encoder import CrossEncoderReranker

GRID = (0, -0.5, -1, -1.5, -2, -2.5)


def run(directory, output, dense_path="ann"):
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    questions = [json.loads(x) for x in (directory / "cases.jsonl").read_text().splitlines()]
    dev = [q for q in questions if q["split"] == "dev"]
    s = environment(directory)
    manifest = read(directory / "manifest.json")
    if any(
        sha((directory / name).read_bytes()) != manifest[key]
        for name, key in (("cases.jsonl", "cases_sha256"), ("corpus.json", "corpus_sha256"))
    ):
        raise ValueError("Frozen calibration questions or corpus changed")
    generation = UUID(read(directory / "build.json")["generation"])
    # Capacity fixtures keep the historical stress generation separate from the active pointer.
    requested_generation = generation if manifest.get("capacity_only") else None
    s = s.model_copy(
        update={
            "database_url": SecretStr(
                make_conninfo(
                    s.database_url.get_secret_value(), options="-c statement_timeout=30000"
                )
            )
        }
    )
    index = IndexService(s)
    ranker = CrossEncoderReranker(s)
    corpus = read(directory / "corpus.json")
    allowed = {
        commit: {
            doc["id"]
            for doc in corpus
            if (doc["project"], doc["repo"], doc["actor"])
            == (s.project_id, s.repository, s.local_actor)
            and doc["commit"] in (None, commit)
        }
        for commit in {q["commit"] for q in dev}
    }
    frozen_source = source_digest()
    dump(
        output / "manifest.json",
        dict(
            source_digest=frozen_source,
            dense_path=dense_path,
            grid=GRID,
            generation=str(generation),
            corpus_sha256=manifest["corpus_sha256"],
            statement_timeout_ms=30000,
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
                dense_path=dense_path,
                execution_mode="fixture",
                include_unknown=True,
                commit=q["commit"],
                evaluation_generation=requested_generation,
            )
            if raw["actual_mode"] != "hybrid" or str(raw["generation_id"]) != str(generation):
                raise ValueError("Calibration did not use the expected hybrid generation")
            if dense_path == "exact" and raw["dense_path"] != "exact":
                raise ValueError("Requested exact cosine comparison was not executed")
            hits = raw["hits"]
            if any(str(h["memory_id"]) not in allowed[q["commit"]] for h in hits):
                raise ValueError("Calibration returned a record outside the labeled scope")
            scores = ranker.rerank(q["query"], [h["snippet"] for h in hits])
            ordered = sorted(
                zip(hits, scores, strict=True),
                key=lambda pair: (-pair[1], -pair[0]["rrf_score"], pair[0]["memory_id"]),
            )
            row = {
                "id": q["id"],
                "qrels": q["qrels"],
                "dense_path": raw.get("dense_path"),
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
    if source_digest() != frozen_source:
        raise ValueError("Evaluation source changed during calibration")
    dump(output / "metrics.json", dict(metrics=out, selected=selected))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--dense-path", choices=("ann", "exact"), default="ann")
    a = p.parse_args()
    run(a.directory.resolve(), a.out.resolve(), a.dense_path)
