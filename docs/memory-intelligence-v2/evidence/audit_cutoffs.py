"""Recompute development-only reranker metrics from first-stage candidate receipts."""

import argparse
import hashlib
import json
import math
from collections import Counter
from pathlib import Path


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audit(source, run):
    protocol = json.loads((run / "manifest.json").read_bytes())
    questions = [
        json.loads(line) for line in (source / "cases.jsonl").read_text().splitlines()
    ]
    dev = {q["id"]: q for q in questions if q["split"] == "dev"}
    corpus = json.loads((source / "corpus.json").read_bytes())
    allowed = {
        commit: {
            r["id"]
            for r in corpus
            if r["commit"] in (None, commit)
            and (r["project"], r["repo"], r["actor"])
            == ("mi2bench", "eval/memory", "mi2eval")
        }
        for commit in {q["commit"] for q in dev.values()}
    }
    raw = [json.loads(line) for line in (run / "raw.jsonl").read_text().splitlines()]
    assert (
        protocol["partition"] == "dev"
        and sha(source / "cases.jsonl") == protocol["qrels"]
    )
    assert len(raw) == len(dev) == 80 and {r["id"] for r in raw} == set(dev)
    stages = Counter()
    candidate_targets = 0
    for row in raw:
        q = dev[row["id"]]
        assert row["qrels"] == q["qrels"] and len(q["qrels"]) <= 1
        ids = [key for key, value in row["scores"]]
        scores = [value for key, value in row["scores"]]
        assert len(ids) == len(set(ids)) <= 16 and set(ids) <= allowed[q["commit"]]
        assert scores == sorted(scores, reverse=True) and all(
            math.isfinite(s) for s in scores
        )
        candidate_targets += bool(set(ids).intersection(row["qrels"]))
        stages[row.get("dense_path", "unrecorded")] += 1
    answerable = sum(bool(row["qrels"]) for row in raw)
    assert answerable == 72
    metrics = {}
    recorded = json.loads((run / "metrics.json").read_bytes())["metrics"]
    for cutoff in protocol["grid"]:
        ranks = []
        false_returns = 0
        for row in raw:
            ids = [key for key, value in row["scores"] if value >= cutoff][:5]
            if row["qrels"]:
                target = row["qrels"][0]
                if target in ids:
                    ranks.append(1 + ids.index(target))
            else:
                false_returns += bool(ids)
        rates = {
            "recall5": len(ranks) / 72,
            "precision5": len(ranks) / (72 * 5),
            "ndcg5": sum(1 / math.log2(pos + 1) for pos in ranks) / 72,
            "mrr5": sum(1 / pos for pos in ranks) / 72,
            "no_answer_rate": false_returns / 8,
        }
        expected = recorded[str(cutoff)]
        assert all(
            math.isclose(value, expected[key], abs_tol=1e-12)
            for key, value in rates.items()
        )
        passed = (
            rates["recall5"] >= 0.80
            and rates["precision5"] >= 0.15
            and rates["ndcg5"] >= 0.70
            and rates["no_answer_rate"] <= 0.25
        )
        assert passed == expected["pass"]
        metrics[str(cutoff)] = {
            "target_hits": len(ranks),
            "false_returns": false_returns,
            **rates,
            "met_development_thresholds": passed,
        }
    return {
        "development_queries": len(raw),
        "positive_queries": answerable,
        "negative_queries": 8,
        "target_in_first_stage_candidates": candidate_targets,
        "paths": dict(stages),
        "unauthorized_candidates": 0,
        "metrics": metrics,
        "sha256": {
            f: sha(run / f) for f in ("manifest.json", "raw.jsonl", "metrics.json")
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.source, args.run), indent=2))
