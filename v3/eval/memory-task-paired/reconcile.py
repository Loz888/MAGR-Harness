"""Reconcile per-task totals with the persisted per-operation fixture records."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
from xml.etree import ElementTree


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def evidence(directory):
    cases = lines(directory / "tasks.jsonl")
    receipts = lines(directory / "operation-budget-receipts.jsonl")
    manifest = json.loads((directory / "manifest.json").read_text())
    completion = json.loads((directory / "completion.json").read_text())
    summary = json.loads((directory / "summary.json").read_text())
    paths = [
        directory / name
        for name in (
            "manifest.json",
            "completion.json",
            "tasks.jsonl",
            "summary.json",
            "operation-budget-receipts.jsonl",
        )
    ]
    measures_file = directory / "metrics.json"
    archived = json.loads(measures_file.read_text())["cells"] if measures_file.exists() else {}
    material = (
        "cases.jsonl",
        "raw.jsonl",
        "metrics.json",
        "acceptance.json",
        "failures.md",
        "report.md",
        "independent_review.md",
        "independent-audit.json",
    )
    paths.extend(directory / name for name in material if (directory / name).exists())
    initial = directory / "manifest-at-execution.json"
    if initial.exists():
        paths.append(initial)
    xml = directory.with_suffix(".xml")
    paths.extend([xml, directory.with_suffix(".log")])
    junit = ElementTree.parse(xml).getroot().find("testsuite")
    by_run = defaultdict(list)
    for row in receipts:
        by_run[row["run_id"]].append(row)
    mismatch = []
    owned = [r for r in cases if r.get("run")]
    for task in owned:
        operations = by_run[task["run"]]
        model = [r for r in operations if r["kind"] == "model"]
        measured = {
            "calls": len(model),
            "captured_calls": len(model),
            "tools": sum(r["actual_units"] for r in operations if r["budget_kind"] == "tool"),
            "reference_bytes": sum(r["reference_bytes"] for r in model),
            "requests_with_references": sum(r["reference_messages"] > 0 for r in model),
        }
        if any(task.get(k) != v for k, v in measured.items()):
            mismatch.append([task["split"], task["case"], task["arm"]])
    extra = set(by_run) - {r["run"] for r in owned}
    split_sizes = Counter((r["split"], r["case"], r["arm"]) for r in cases)
    cells = {}
    for group, item in summary["cells"].items():
        selected = [r for r in cases if r["split"] + "/" + r["arm"] == group]
        cells[group] = {
            **item,
            **{
                key: archived[group][key]
                for key in ("success_interval_95_wilson", "latency_p95_nearest_rank_seconds")
                if group in archived
            },
            "retrieved_or_summary_inventory": sum(r.get("retrieved", 0) for r in selected),
            "observed_reference_utf8_bytes_all_requests": sum(
                r.get("reference_bytes", 0) for r in selected
            ),
        }
    first_case = cases[0]
    fields = (
        "arm",
        "kind",
        "status",
        "success",
        "calls",
        "tools",
        "reference_bytes",
        "requests_with_references",
        "selected_reference_used",
        "wrong_reference_used",
        "latency_s",
    )
    return {
        "run_directory": ".local/" + directory.name,
        "source_sha": manifest["source_sha"],
        "corpus_sha256": manifest["corpus_sha256"],
        "index": {
            k: manifest["index_manifest"][k]
            for k in (
                "dimension",
                "eligible",
                "revision",
                "manifest_hash",
                "signature",
            )
        },
        "indexed_documents": len(manifest["index_manifest"]["documents"]),
        "sandbox_image": manifest["sandbox_image"],
        "execution": completion,
        "controller_junit": {
            k: int(junit.get(k)) for k in ("tests", "failures", "errors", "skipped")
        },
        "raw_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
        "reconciliation": {
            "unique_task_split_arm_keys": len(split_sizes),
            "duplicate_keys": sum(count - 1 for count in split_sizes.values()),
            "coding_runs": len({r["run"] for r in owned}),
            "distinct_receipts": len({r["reservation_id"] for r in receipts}),
            "rows_by_operation_kind": dict(Counter(r["kind"] for r in receipts)),
            "known_model_calls": sum(
                r["kind"] == "model" and r["call_status"] == "known" for r in receipts
            ),
            "dispatch_intent_digest_mismatches": sum(
                r["kind"] == "model" and r["intent_sha256"] != r["dispatched_hash"]
                for r in receipts
            ),
            "distinct_idempotency_and_dispatch_digests": sum(
                r["kind"] == "model" and r["request_hash"] != r["dispatched_hash"] for r in receipts
            ),
            "task_or_dispatch_counter_mismatches": mismatch,
            "unmapped_receipt_runs": len(extra),
        },
        "first_sample": {
            "case": first_case["case"],
            "split": first_case["split"],
            "arms": [
                {k: r.get(k) for k in fields}
                for r in cases
                if (r["split"], r["case"]) == (first_case["split"], first_case["case"])
            ],
        },
        "cells": cells,
        "paired_vs_none": summary["paired_vs_none"],
        "unsuccessful_tasks": [
            {k: r.get(k) for k in ("split", "case", "arm", "status", "feedback", "reason")}
            for r in cases
            if not r["success"]
        ],
        "provider_token_savings": None,
        "live_business_quality": "NOT_RUN",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps(evidence(args.directory), ensure_ascii=False, indent=2))
