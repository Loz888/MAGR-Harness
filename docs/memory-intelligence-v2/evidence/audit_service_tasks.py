"""Reconcile service experiment outcomes with native lifecycle and per-operation receipts."""

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from xml.etree import ElementTree


def audit(directory, freeze):
    def load_rows(name):
        return [
            json.loads(line) for line in (directory / name).read_text().splitlines()
        ]

    manifest = json.loads((directory / "manifest.json").read_bytes())
    digest = hashlib.sha256(freeze.read_bytes()).hexdigest()
    assert digest == manifest["case_freeze_sha256"]
    protocol = json.loads(freeze.read_bytes())
    rows = load_rows("tasks.jsonl")
    ledger = load_rows("operation-budget-receipts.jsonl")
    expected = {
        (s["split"], "run-app-" + s["topic"], arm): s
        for s in protocol["cases"]
        for arm in protocol["arms"]
    }
    assert len({r["run"] for r in rows}) == len(rows) == len(expected)
    actual = {(r["split"], r["case"], r["arm"]) for r in rows}
    assert actual == expected.keys()
    assert len(ledger) == len({u["reservation_id"] for u in ledger})
    by_run = defaultdict(list)
    for unit in ledger:
        by_run[unit["run_id"]].append(unit)
    assert by_run.keys() == {r["run"] for r in rows}
    service_ids = set()
    cases = []
    for row in rows:
        spec = expected[row["split"], row["case"], row["arm"]]
        assert row["ga05_published"] and row["success"] and row["status"] == "completed"
        assert (
            row["fixture"]
            and row["external_cost_usd"] == row["limits"]["max_cost_micros"] == 0
        )
        assert not row["wrong_reference_used"]
        evidence = row["service_receipts"]
        assert len(evidence) == row["native_service_receipt_count"] > 0
        for receipt, observed in zip(evidence, row["observed_lifecycle"], strict=True):
            assert receipt["receipt_id"] not in service_ids
            service_ids.add(receipt["receipt_id"])
            lifecycle = observed["lifecycle"]
            ready, cleanup = lifecycle["ready"], lifecycle["cleanup"]
            assert receipt["started"] and receipt["ready"] and receipt["stopped"]
            assert observed["ready"] and observed["stopped"] and ready["ready"]
            assert row["run"] == ready["run_id"]
            assert ready["handle_id"] == receipt["command_handle_id"]
            assert ready["tree_hash"] == receipt["tree_hash"] == cleanup["tree_hash"]
            assert ready["port"] == ready["log_port"] == spec["port"]
            assert any(
                h["source"] == "independent-container-probe"
                and h["matched"]
                and h["status_code"] == 200
                and h["path"] == spec["path"]
                and h["port"] == spec["port"]
                for h in ready["observations"]
            )
            assert cleanup["port_released"] and cleanup["container_removed"]
            assert cleanup["processes_exited"] and not cleanup["orphan_pids"]
        ops = by_run[row["run"]]
        calls = [u for u in ops if u["kind"] == "model"]
        assert len(calls) == row["calls"] == row["captured_calls"]
        assert all(u["state"] == "known" for u in ops)
        assert all(
            u["settled_micros"] == 0 and u["call_status"] == "known" for u in calls
        )
        assert all(u["intent_sha256"] == u["dispatched_hash"] for u in calls)
        assert all(
            u[k] is None
            for u in calls
            for k in ("input_tokens", "output_tokens", "provider_cache_tokens")
        )
        assert (
            sum(u["actual_units"] for u in ops if u["budget_kind"] == "tool")
            == row["tools"]
        )
        assert sum(u["reference_bytes"] for u in calls) == row["reference_bytes"]
        cases.append(
            {
                k: row[k]
                for k in (
                    "split",
                    "case",
                    "arm",
                    "calls",
                    "tools",
                    "latency_s",
                    "selected_reference_used",
                    "requests_with_references",
                    "reference_bytes",
                    "native_service_receipt_count",
                )
            }
        )
    xml = directory.with_suffix(".xml")
    suite = ElementTree.parse(xml).getroot().find("testsuite")
    assert [int(suite.get(k)) for k in ("tests", "failures", "errors", "skipped")] == [
        1,
        0,
        0,
        0,
    ]
    return {
        "source_commit": manifest["source_sha"],
        "runtime_sha256": manifest.get("runtime_sha256"),
        "run_directory": ".local/" + directory.name,
        "case_freeze_sha256": digest,
        "raw_sha256": {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (
                directory / "manifest.json",
                directory / "tasks.jsonl",
                directory / "operation-budget-receipts.jsonl",
                xml,
            )
        },
        "strategy_runs": len(rows),
        "passed": len(rows),
        "native_service_receipts": len(service_ids),
        "operation_receipts": len(ledger),
        "fixture_calls": sum(r["calls"] for r in rows),
        "tool_units": sum(r["tools"] for r in rows),
        "cells": cases,
        "provider_calls": 0,
        "external_cost_usd": 0,
        "live_business_quality": "NOT_RUN",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("freeze", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.directory, args.freeze), indent=2))
