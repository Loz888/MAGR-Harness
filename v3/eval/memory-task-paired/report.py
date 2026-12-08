"""Aggregate actual per-case measurements, preserving missing data."""

import argparse
import collections
import json
from pathlib import Path
from statistics import median

from cases import ARMS


def summarize(records):
    summary = {}
    for split in ("dev", "holdout"):
        for arm in ARMS:
            selected = [r for r in records if (r["arm"], r["split"]) == (arm, split)]
            if not selected:
                continue
            elapsed = [r["latency_s"] for r in selected if "latency_s" in r]
            summary[f"{split}/{arm}"] = {
                "tasks": len(selected),
                "passed": sum(r["success"] for r in selected),
                "statuses": dict(collections.Counter(r["status"] for r in selected)),
                "kinds": dict(collections.Counter(r["kind"] for r in selected)),
                "model_calls_known": sum(r.get("calls", 0) for r in selected),
                "tool_calls_known": sum(r.get("tools", 0) for r in selected),
                "task_latency_s_total": round(sum(elapsed), 4),
                "task_latency_s_median": median(elapsed) if elapsed else None,
                "tasks_missing_call_or_latency_receipts": sum(
                    "calls" not in r or "latency_s" not in r for r in selected
                ),
                "requests_with_references": sum(
                    r.get("requests_with_references", 0) for r in selected
                ),
                "tasks_with_observed_reference_use": sum(
                    r.get("selected_reference_used", False) for r in selected
                ),
                "wrong_path_uses": sum(r.get("wrong_reference_used", False) for r in selected),
                "human_reviews": sum(r.get("human_reviews", 0) for r in selected),
                "provider_input_tokens": None,
                "provider_output_tokens": None,
                "provider_cache_tokens": None,
                "external_model_cost_usd": sum(r["external_cost_usd"] for r in selected),
            }
    comparisons = []
    for split in ("dev", "holdout"):
        baseline = {r["case"]: r for r in records if r["split"] == split and r["arm"] == "none"}
        for arm in ARMS[1:]:
            pairs = [
                (baseline[r["case"]], r) for r in records if r["split"] == split and r["arm"] == arm
            ]
            if not pairs:
                continue
            comparable = [
                (a, b)
                for a, b in pairs
                if "calls" in a and "calls" in b and "tools" in a and "tools" in b
            ]
            comparisons.append(
                {
                    "split": split,
                    "arm": arm,
                    "paired_tasks": len(pairs),
                    "wins": sum(b["success"] and not a["success"] for a, b in pairs),
                    "losses": sum(a["success"] and not b["success"] for a, b in pairs),
                    "ties": sum(a["success"] == b["success"] for a, b in pairs),
                    "usage_pairs": len(comparable),
                    "calls_delta": sum(b["calls"] - a["calls"] for a, b in comparable),
                    "tools_delta": sum(b["tools"] - a["tools"] for a, b in comparable),
                }
            )
    return {
        "cells": summary,
        "paired_vs_none": comparisons,
        "provider_token_savings": None,
        "live_business_quality": "NOT_RUN",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    root = parser.parse_args().directory
    rows = [json.loads(line) for line in (root / "tasks.jsonl").read_text().splitlines()]
    identities = [(r["split"], r["case"], r["arm"]) for r in rows]
    assert len(identities) == len(set(identities))
    result = summarize(rows)
    (root / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
