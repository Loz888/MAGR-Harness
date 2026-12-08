"""Recompute large-generation metrics and authorized IDs independently of retrieval code."""

import argparse
import hashlib
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

from audit_quality import rows, sha

ARMS = ("bm25", "dense", "hybrid", "hybrid_rerank")


def audit(run, data):
    manifest = json.loads((run / "manifest.json").read_bytes())
    metrics = json.loads((run / "metrics.json").read_bytes())
    assert manifest["candidate_k"] == 16 and manifest["requested_top_k"] == 10
    assert manifest["logit"] == -2
    for name in ("corpus.json", "cases.jsonl"):
        assert sha(data / name) == manifest["files"][name]
    assert sha(run / "cases.jsonl") == sha(data / "cases.jsonl")
    cases = {q["id"]: q for q in rows(run / "cases.jsonl")}
    corpus = json.loads((data / "corpus.json").read_bytes())
    measurements = rows(run / "raw.jsonl")
    assert len(measurements) == len(cases) * len(ARMS)
    assert {(r["case"], r["arm"]) for r in measurements} == {
        (key, arm) for key in cases for arm in ARMS
    }
    families = [
        {q["family"] for q in cases.values() if q["split"] == split}
        for split in ("dev", "holdout")
    ]
    assert families[0].isdisjoint(families[1])
    allowed = {}
    for commit in sorted({q["commit"] for q in cases.values()}, key=lambda value: value or ""):
        ids = {
            row["id"]
            for row in corpus
            if (row["project"], row["repo"], row["actor"])
            == ("mi2bench", "eval/memory", "mi2eval")
            and row["commit"] in (None, commit)
        }
        stamp = manifest["permissions"][commit or "none"]
        assert len(ids) == stamp["count"]
        assert (
            hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()
            == stamp["idset_sha256"]
        )
        allowed[commit] = ids
    groups = defaultdict(list)
    sources = Counter()
    for r in measurements:
        q = cases[r["case"]]
        assert all(q[k] == r[k] for k in ("qrels", "split", "commit"))
        hits = r["ids"]
        assert len(set(hits)) == len(hits) <= 10
        assert set(hits) <= allowed[q["commit"]] and not r["unauthorized"]
        if r["ok"]:
            assert (
                r["actual"] == r["arm"]
                and r["document_embeddings_computed_online"] == 0
            )
            for _, source, flag in zip(
                hits, r["source_modes"], r["requires_reverification"], strict=True
            ):
                assert source != "unknown" or flag
                sources[source] += 1
        for k in (5, 10):
            credited = hits[:k] if r["ok"] else []
            ranks = [idx for idx, hit in enumerate(credited, 1) if hit in q["qrels"]]
            groups[r["arm"], q["split"], k].append(
                (len(q["qrels"]), ranks, bool(hits), r["ok"])
            )
    measured = {}
    for (arm, split, k), cases_at_k in groups.items():
        positives = [(n, r) for n, r, _, _ in cases_at_k if n]
        negatives = [returned for n, _, returned, _ in cases_at_k if not n]
        assert len(positives) == 72 and len(negatives) == 8
        computed = {
            f"recall{k}": mean(len(r) / n for n, r in positives),
            f"precision{k}": mean(len(r) / k for _, r in positives),
            f"mrr{k}": mean(1 / r[0] if r else 0 for _, r in positives),
            f"ndcg{k}": mean(
                sum(1 / math.log2(i + 1) for i in ranks)
                / sum(1 / math.log2(i + 1) for i in range(1, min(n, k) + 1))
                for n, ranks in positives
            ),
            f"false_returns{k}": sum(negatives),
            "requested_mode_successes": sum(ok for _, _, _, ok in cases_at_k),
        }
        cell = arm + ":" + split
        for key, value in computed.items():
            assert math.isclose(value, metrics[cell][key], rel_tol=0, abs_tol=1e-12), (
                cell,
                key,
            )
        measured.setdefault(cell, {}).update(computed)
    return {
        "source_commit": manifest["production_commit"],
        "measurements": len(measurements),
        "scope_sizes": {k or "none": len(v) for k, v in allowed.items()},
        "source_modes_of_hits": dict(sources),
        "metrics": measured,
        "sha256": {
            n: sha(run / n)
            for n in ("manifest.json", "raw.jsonl", "metrics.json", "cases.jsonl")
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("data", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.run, args.data), indent=2))
