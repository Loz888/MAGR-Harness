"""Independently recompute the primary four-arm gate using only frozen files and returned IDs."""

import argparse
import hashlib
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audit(run, data):
    cases = {r["id"]: r for r in rows(run / "cases.jsonl")}
    docs = {r["id"]: r for r in json.loads((data / "corpus.json").read_bytes())}
    raw = rows(run / "raw.jsonl")
    manifest = json.loads((run / "manifest.json").read_bytes())
    scores = json.loads((run / "metrics.json").read_bytes())
    assert (
        sha(run / "cases.jsonl")
        == manifest["cases_sha256"]
        == sha(data / "cases.jsonl")
    )
    assert sha(data / "corpus.json") == manifest["qrels_corpus_sha256"]
    assert (
        not manifest["source_dirty"]
        and manifest["top_k"] == 5
        and manifest["budget_k"] == 16
    )
    assert len(raw) == len(cases) * len(manifest["arms"])
    assert {(r["mode"], r["case"]) for r in raw} == {
        (arm, case) for arm in manifest["arms"] for case in cases
    }
    dataset = json.loads((data / "manifest.json").read_bytes())
    unknown_markers = defaultdict(int)
    version_fields = defaultdict(int)
    groups = defaultdict(list)
    families = defaultdict(set)
    for case in cases.values():
        families[case["split"]].add(case["family"])
    assert not families["dev"] & families["holdout"]
    for r in raw:
        c = cases[r["case"]]
        assert (r["qrels"], r["split"], r["no_answer"]) == (
            c["qrels"],
            c["split"],
            c["no_answer"],
        )
        assert all(t in docs for t in c["qrels"])
        hits = r["hits"]
        assert len(hits) == len(set(hits)) <= 5
        unauthorized = []
        for item, hit in zip(r["scores"], hits, strict=True):
            d = docs[hit]
            if not (
                item["memory_id"] == hit
                and (d["project"], d["repo"], d["actor"])
                == ("mi2bench", "eval/memory", "mi2eval")
                and (d["commit"] is None or c["commit"] == d["commit"])
                and (
                    item["source_mode"] == c["mode"]
                    or (
                        item["source_mode"] == "unknown"
                        and dataset["include_unknown_legacy"]
                    )
                )
            ):
                unauthorized.append(hit)
            if item["source_mode"] == "unknown":
                unknown_markers[str(item.get("requires_reverification"))] += 1
            if "requires_reverification" in item:
                flag = item["requires_reverification"]
                assert isinstance(flag, bool)
                state = item["version_status"]
                expected = item["source_mode"] == "unknown" or state in {"historical", "stale"}
                assert flag == expected, (r["case"], hit, state, flag)
                version_fields["present"] += 1
            else:
                version_fields["absent"] += 1
        assert unauthorized == r["unauthorized"]
        ranks = [i for i, hit in enumerate(hits, 1) if hit in c["qrels"]]
        relevant = len(c["qrels"])
        groups[r["mode"], c["split"]].append(
            {
                "answered": bool(relevant),
                "returned": bool(hits),
                "ok": r["ok"],
                "acl_errors": len(unauthorized),
                "recall5": len(ranks) / relevant if relevant else None,
                "precision5": len(ranks) / 5,
                "mrr5": 1 / ranks[0] if ranks else 0,
                "ndcg5": (
                    sum(1 / math.log2(i + 1) for i in ranks)
                    / sum(1 / math.log2(i + 1) for i in range(1, min(5, relevant) + 1))
                    if relevant
                    else None
                ),
            }
        )
    result = {}
    for (arm, split), group in sorted(groups.items()):
        tagged = [r for r in group if r["answered"]]
        empty = [r for r in group if not r["answered"]]
        computed = {
            k: statistics.mean(r[k] for r in tagged)
            for k in ("recall5", "precision5", "mrr5", "ndcg5")
        }
        computed.update(
            answerable=len(tagged),
            empty=len(empty),
            queries=len(group),
            false_returns=sum(r["returned"] for r in empty),
            no_answer_false_return=statistics.mean(r["returned"] for r in empty),
            unauthorized=sum(r["acl_errors"] for r in group),
            completed_as_requested=sum(r["ok"] for r in group),
        )
        recorded = scores[f"{arm}:{split}"]
        for key, value in computed.items():
            assert math.isclose(value, recorded[key], abs_tol=1e-12), (
                arm,
                split,
                key,
                value,
                recorded[key],
            )
        computed["pass"] = (
            computed["recall5"] >= 0.80
            and computed["precision5"] >= 0.15
            and computed["ndcg5"] >= 0.70
            and computed["no_answer_false_return"] <= 0.25
            and computed["unauthorized"] == 0
            and computed["completed_as_requested"] == len(group)
        )
        assert computed["pass"] == recorded["pass"]
        result[f"{arm}:{split}"] = computed
    return {
        "source_commit": manifest["commit"],
        "cases": len(cases),
        "rows": len(raw),
        "sha256": {
            n: sha(run / n)
            for n in ("manifest.json", "cases.jsonl", "raw.jsonl", "metrics.json")
        },
        "metrics": result,
        "unknown_reverification_field_observations": dict(unknown_markers),
        "public_version_fields": dict(version_fields),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path)
    parser.add_argument("data", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.run, args.data), indent=2))
