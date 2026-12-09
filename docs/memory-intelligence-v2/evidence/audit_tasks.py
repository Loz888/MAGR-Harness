"""Independently audit the frozen paired fixture experiment from per-operation receipts."""

import argparse
import hashlib
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def audit(directory, freeze):
    protocol = json.loads(freeze.read_text())
    manifest = json.loads((directory / "manifest.json").read_text())
    completion = json.loads((directory / "completion.json").read_text())
    assert (
        completion["runtime_before"]
        == completion["runtime_after"]
        == manifest["runtime_sha256"]
    )
    assert not completion["runtime_changed_during_execution"]
    rows = records(directory / "tasks.jsonl")
    keys = [(r["split"], r["case"], r["arm"]) for r in rows]
    expected = {(c["split"], c["id"]) for c in protocol["cases"]}
    expected.update((split, "general-" + split) for split in ("dev", "holdout"))
    assert (
        len(set(keys))
        == len(keys)
        == completion["expected_runs"]
        == completion["observed_runs"]
    )
    assert set(keys) == {
        (split, case, arm) for split, case in expected for arm in protocol["arms"]
    }
    assert {c for s, c in expected if s == "dev"}.isdisjoint(
        c for s, c in expected if s == "holdout"
    )
    units = records(directory / "operation-budget-receipts.jsonl")
    assert len({u["reservation_id"] for u in units}) == len(units)
    per_run = defaultdict(list)
    for unit in units:
        per_run[unit["run_id"]].append(unit)
    coding = [r for r in rows if r["kind"] != "general"]
    assert len({r["run"] for r in coding}) == len(coding)
    assert {r["run"] for r in coding} == set(per_run)
    for r in coding:
        ledger = per_run[r["run"]]
        calls = [u for u in ledger if u["kind"] == "model"]
        assert len(calls) == r["calls"] == r["captured_calls"]
        assert all(
            u["call_status"] == "known" and u["settled_micros"] == 0 for u in calls
        )
        assert all(u["intent_sha256"] == u["dispatched_hash"] for u in calls)
        assert r["tools"] == sum(
            u["actual_units"] for u in ledger if u["budget_kind"] == "tool"
        )
        assert r["reference_bytes"] == sum(u["reference_bytes"] for u in calls)
        assert r["requests_with_references"] == sum(
            u["reference_messages"] > 0 for u in calls
        )
        assert len({u["goal_sha256"] for u in calls}) == 1
        assert all(
            u[k] is None
            for u in calls
            for k in ("input_tokens", "output_tokens", "provider_cache_tokens")
        )
    assert all(r["fixture"] and r["external_cost_usd"] == 0 for r in rows)
    assert all(
        r[k] is None
        for r in rows
        for k in ("input_tokens", "output_tokens", "provider_cache_tokens")
    )
    result = {}
    for split in ("dev", "holdout"):
        for arm in protocol["arms"]:
            group = [r for r in rows if r["arm"] == arm and r["split"] == split]
            latency = sorted(r["latency_s"] for r in group)
            result[f"{split}/{arm}"] = {
                "tasks": len(group),
                "outcomes": dict(Counter(r["status"] for r in group)),
                "passed": sum(r["success"] for r in group),
                "fixture_calls": sum(r["calls"] for r in group),
                "tool_units": sum(r["tools"] for r in group),
                "with_observed_reference_use": sum(
                    r["selected_reference_used"] for r in group
                ),
                "wrong_reference_uses": sum(r["wrong_reference_used"] for r in group),
                "human_reviews": sum(r["human_reviews"] for r in group),
                "latency_seconds_median": median(latency),
                "latency_seconds_p95_nearest_rank": latency[
                    math.ceil(len(latency) * 0.95) - 1
                ],
            }
    return {
        "source_commit": manifest["source_sha"],
        "freeze_sha256": digest(freeze),
        "files": {
            f: digest(directory / f)
            for f in (
                "manifest.json",
                "completion.json",
                "tasks.jsonl",
                "operation-budget-receipts.jsonl",
            )
        },
        "tasks": len(expected),
        "strategy_runs": len(rows),
        "coding_runs": len(coding),
        "distinct_receipts": len(units),
        "cells": result,
        "provider_calls": 0,
        "provider_tokens": None,
        "provider_cache_tokens": None,
        "external_cost_usd": 0,
        "live_business_quality": "NOT_RUN",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("freeze", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.directory, args.freeze), ensure_ascii=False, indent=2))
