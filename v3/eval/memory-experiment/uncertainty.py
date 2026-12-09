"""Compute family bootstrap intervals and Wilson negative-case intervals from retained rankings."""

import argparse
import hashlib
import json
import math
import random
import statistics
from collections import defaultdict
from pathlib import Path

from current_scope_quality import grades


def wilson(successes, total):
    z = 1.959963984540054
    p = successes / total
    denom = 1 + z * z / total
    middle = (p + z * z / (2 * total)) / denom
    radius = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denom
    return [max(0.0, middle - radius), min(1.0, middle + radius)]


def calculate(raw, cutoff):
    rows = [json.loads(line) for line in raw.read_text().splitlines()]
    keys = sorted({(r.get("arm") or r["mode"], r["split"]) for r in rows})
    result = {}
    for arm, split in keys:
        buckets = defaultdict(list)
        false_returns = negative = errors = 0
        for row in rows:
            if (row.get("arm") or row["mode"], row["split"]) != (arm, split):
                continue
            ids = row["ids"] if "ids" in row else row["hits"]
            if row["qrels"]:
                credited = ids if row["ok"] and not row["unauthorized"] else []
                buckets[row["family"]].append(grades(credited, row["qrels"], cutoff))
            else:
                negative += 1
                false_returns += bool(ids)
                errors += not row["ok"]
        means = [
            {key: statistics.mean(x[key] for x in values) for key in values[0]}
            for values in buckets.values()
        ]
        rng = random.Random(20261208)
        draws = {key: [] for key in means[0]}
        for _ in range(1000):
            sample = rng.choices(means, k=len(means))
            for key in draws:
                draws[key].append(statistics.mean(v[key] for v in sample))
        result[arm + ":" + split] = {
            "positive_families": len(means),
            "negative_cases": negative,
            "negative_unavailable": errors,
            "negative_false_returns": false_returns,
            "negative_wilson_ci95": wilson(false_returns, negative),
            "positive_family_bootstrap_ci95": {
                key: [sorted(dist)[24], sorted(dist)[974]] for key, dist in draws.items()
            },
        }
    return result


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("raw", type=Path)
    args.add_argument("output", type=Path)
    args.add_argument("--cutoffs", type=int, choices=(5, 10), nargs="+", required=True)
    cmd = args.parse_args()
    with cmd.output.open("x") as out:
        json.dump(
            {
                "raw_sha256": hashlib.sha256(cmd.raw.read_bytes()).hexdigest(),
                "bootstrap_draws": 1000,
                "bootstrap_seed": 20261208,
                "metrics": {k: calculate(cmd.raw, k) for k in cmd.cutoffs},
            },
            out,
            sort_keys=True,
            indent=2,
        )
        out.write("\n")
