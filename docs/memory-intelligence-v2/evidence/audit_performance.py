"""Reconcile one frozen performance tier with raw request and model timing receipts."""

import argparse
import hashlib
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

ARMS = ("bm25", "dense", "hybrid", "hybrid_rerank")
CONCURRENCY = (1, 5, 10, 50)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def read(path):
    return json.loads(path.read_bytes())


def check(condition, detail):
    if not condition:
        raise ValueError(detail)


def rank_ms(seconds):
    values = sorted(seconds)
    return {
        f"p{p}": 1000 * values[math.ceil(len(values) * p / 100) - 1] if values else None
        for p in (50, 95, 99)
    }


def audit(run, profile, source):
    manifest = read(run / "manifest.json")
    accepted = read(run / "acceptance.json")
    inputs = read(source / "manifest.json")
    resources = read(profile / "resources.json")["units"]
    metrics = read(run / "metrics.json")
    check(
        manifest["mode"] == "performance" and manifest["split"] == "dev",
        "experiment type",
    )
    check(
        manifest["arms"] == list(ARMS) and manifest["concurrency"] == list(CONCURRENCY),
        "arms",
    )
    check(manifest["top_k"] == 5 and manifest["budget_k"] == 16, "candidate budget")
    check(manifest["pg_statement_timeout_ms"] == 30000, "SQL timeout")
    check(not manifest["source_dirty"] and accepted["stable_source"], "source checkout")
    check(
        manifest["source_digest"]
        == accepted["start_source_digest"]
        == accepted["end_source_digest"],
        "source drift",
    )
    check(
        sha(run / "source-files.json") == manifest["file_hashes"],
        "source file manifest",
    )
    check(
        sha(run / "cases.jsonl")
        == sha(source / "cases.jsonl")
        == inputs["cases_sha256"]
        == manifest["cases_sha256"],
        "cases",
    )
    check(
        sha(source / "manifest.json") == manifest["corpus_manifest"], "corpus manifest"
    )
    check(
        sha(source / "corpus.json") == manifest["qrels_corpus_sha256"], "corpus bytes"
    )
    check(
        manifest["generation"] == read(source / "generation.json")["generation"],
        "generation",
    )
    check(
        accepted["actual_generative_calls"]
        == manifest["model_calls_generative"]
        == manifest["cost_micros"]
        == 0,
        "external calls or cost",
    )
    check(
        (manifest["bge"], manifest["reranker"], manifest["reranker_min_logit"])
        == (
            inputs["bge_signature"],
            inputs["reranker_signature"],
            inputs["reranker_min_logit"],
        ),
        "model identity or rejection threshold",
    )
    cases = [r["id"] for r in records(run / "cases.jsonl") if r["split"] == "dev"]
    groups = defaultdict(list)
    for row in records(run / "raw.jsonl"):
        groups[(row["mode"], row["concurrency"])].append(row)
    clocks = defaultdict(list)
    for timing in records(profile / "model-times.jsonl"):
        clocks[(timing["arm"], timing["concurrency"])].append(timing)
    expected = {(a, c) for a in ARMS for c in CONCURRENCY}
    labels = {f"{a}:{c}" for a, c in expected}
    check(
        set(groups) == set(clocks) == expected
        and set(metrics) == set(resources) == labels,
        "missing or additional cell",
    )
    cells = {}
    for arm, concurrency in sorted(expected):
        key = f"{arm}:{concurrency}"
        rows = sorted(groups[(arm, concurrency)], key=lambda r: r["iteration"])
        warm, *timed = rows
        n = concurrency if inputs.get("capacity_only") else max(10, concurrency)
        check(
            warm["iteration"] == -1 and warm["warmup"] and warm["case"] == cases[0],
            f"{key} warmup",
        )
        check(
            [r["iteration"] for r in timed] == list(range(n)),
            f"{key} measured iterations",
        )
        for i, row in enumerate(timed):
            check(
                not row.get("warmup")
                and row["split"] == "dev"
                and row["case"] == cases[i % len(cases)],
                f"{key} case schedule",
            )
        for row in rows:
            check(
                row["seconds"] > 0 and math.isfinite(row["seconds"]), f"{key} latency"
            )
            check(
                not row["ok"] or (row["actual"] == arm and not row["reason"]),
                f"{key} mode",
            )
            if row["actual"] is not None:
                trace = row["trace"]
                check(
                    trace["requested_mode"] == arm
                    and trace["embedding_signature"] == manifest["bge"],
                    f"{key} retrieval trace",
                )
                check(
                    len(row["hits"]) <= 5
                    and row["hits"] == [s["memory_id"] for s in row["scores"]],
                    f"{key} ordered hits",
                )
                if row["ok"] and arm == "hybrid_rerank":
                    check(
                        trace["reranker_signature"] == manifest["reranker"]
                        and trace["reranker_min_logit"]
                        == manifest["reranker_min_logit"],
                        f"{key} reranker identity",
                    )
        good = [r for r in timed if r["ok"] and not r["unauthorized"]]
        reasons = Counter(r["reason"] or "invalid" for r in timed if not r["ok"])
        m = metrics[key]
        check(m["requests"] == n and m["successes"] == len(good), f"{key} denominator")
        check(
            dict(reasons) == m["failures"]
            and sum(len(r["unauthorized"]) for r in timed) == m["unauthorized"],
            f"{key} failures",
        )
        check(
            m["success_rate"] == len(good) / n and m["wall_seconds"] > 0,
            f"{key} success rate",
        )
        check(
            m["successful_qps"] == len(good) / m["wall_seconds"]
            and m["completed_qps"] == n / m["wall_seconds"],
            f"{key} throughput",
        )
        check(
            rank_ms(r["seconds"] for r in timed) == m["service_latency_ms"]
            and rank_ms(r["seconds"] for r in good) == m["success_latency_ms"],
            f"{key} latency",
        )
        stage = sorted(clocks[(arm, concurrency)], key=lambda r: r["index"])
        check(
            [(r["index"], r["case"]) for r in stage]
            == [(r["iteration"], r["case"]) for r in timed],
            f"{key} model timing match",
        )
        resource = resources[key]
        check(
            resource["requests"] == n and resource["samples"] >= 2,
            f"{key} host samples",
        )
        check(set(resource["models"]) == {"bge_query", "rerank"}, f"{key} model stages")
        for name, observed in resource["models"].items():
            times = [r["seconds"][name] for r in stage if name in r["seconds"]]
            check(
                observed["actual_calls"] == sum(r["calls"].get(name, 0) for r in stage)
                and observed["requests_with_calls"] == len(times)
                and observed["ms_per_request"] == rank_ms(times),
                f"{key} {name} measurements",
            )
        cells[key] = {
            **m,
            "resources": resource,
            "warmup_ok": warm["ok"] and not warm["unauthorized"],
        }
    check(
        accepted["performance_complete"]
        == all(v["success_rate"] == 1 for v in cells.values()),
        "tier gate",
    )
    return {
        "commit": manifest["commit"],
        "source_digest": manifest["source_digest"],
        "generation": manifest["generation"],
        "timed": sum(v["requests"] for v in cells.values()),
        "warmups": len(cells),
        "successes": sum(v["successes"] for v in cells.values()),
        "complete_as_requested": accepted["performance_complete"],
        "cells": cells,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("run", "profile", "source"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            audit(args.run, args.profile, args.source), indent=2, ensure_ascii=False
        )
    )
