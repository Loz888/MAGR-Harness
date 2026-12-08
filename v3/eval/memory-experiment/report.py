"""Assemble raw four-arm results and recompute the sealed candidate status from their manifests."""

import argparse
import json
import shutil
from pathlib import Path

from build import dump, read, sha
from score import ARMS


def write_report(root, output, quality, performance):
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    quality = quality.resolve()
    runs = {"quality": quality, **performance}
    manifests = {name: read(path / "manifest.json") for name, path in runs.items()}
    receipts = {name: read(path / "acceptance.json") for name, path in runs.items()}
    metrics = {name: read(path / "metrics.json") for name, path in runs.items()}
    sources = {key: m["source_digest"] for key, m in manifests.items()}
    stable = len(set(sources.values())) == 1 and all(r["stable_source"] for r in receipts.values())
    if any(m["arms"] != ARMS or m["top_k"] != 5 or m["budget_k"] != 16 for m in manifests.values()):
        raise ValueError("Manifest arms or candidate budget changed")
    case_hash = sha((quality / "cases.jsonl").read_bytes())
    if any(m["cases_sha256"] != case_hash for m in manifests.values()):
        raise ValueError("Different frozen cases")
    shutil.copyfile(quality / "cases.jsonl", output / "cases.jsonl")
    dump(
        output / "manifest.json", {"sources": sources, "cases_sha256": case_hash, "runs": manifests}
    )
    dump(output / "metrics.json", metrics)
    sizes = {}
    with (output / "raw.jsonl").open("x") as raw, (output / "failures.md").open("x") as failed:
        for name, path in runs.items():
            for line in (path / "raw.jsonl").read_text().splitlines():
                raw.write(json.dumps({"run": name, **json.loads(line)}, ensure_ascii=False) + "\n")
            failed.write(f"## {name}\n\n" + (path / "failures.md").read_text() + "\n")
            if name != "quality":
                sizes[name] = read(root / ("final-" + name) / "build.json")
        failed.write(
            "## Initial diagnostics\n\n"
            "The provisional schema benchmark reported SQLSTATE 57014 on 100K BM25. The "
            "first real provider-identity probe rejected an instrumented subclass. Both "
            "raw failures are retained alongside the frozen candidate output.\n"
        )
    accepted = {
        "consistent_sources": stable,
        "retrieval_quality": "PASS" if receipts["quality"]["quality_gate"] and stable else "FAIL",
        "engineering": "SEPARATE_GATE",
        "generative_task_effect": "NOT_RUN",
        "scale": {
            tier: "PASS"
            if tier in receipts and receipts[tier]["performance_complete"] and stable
            else "FAIL"
            if tier in receipts
            else "NOT_RUN"
            for tier in ("1k", "10k", "100k", "1m")
        },
        "model_calls_generative": 0,
        "paid_cost": 0,
    }
    dump(output / "acceptance.json", accepted)
    report = [
        "# Frozen retrieval measurements",
        "",
        f"Source fingerprints agree across measurements: {stable}.",
        "",
        "| Arm | Held-out positives | Recall@5 | Precision@5 | MRR@5 | nDCG@5 |"
        " False return | Unauthorized |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in ARMS:
        value = metrics["quality"][arm + ":holdout"]
        report.append(
            f"| {arm} | {value['answerable']} | {value['recall5']:.3f} | {value['precision5']:.3f} "
            f"| {value['mrr5']:.3f} | {value['ndcg5']:.3f} | "
            f"{value['false_returns']}/{value['empty']} | {value['unauthorized']} |"
        )
    report += [
        "",
        "| Tier | Raw rows | Eligible records | Chunks | Distinct vectors |"
        " Concurrency | Arm | Successes | Successful QPS | P95 ms, all attempts |",
        "|---|---:|---:|---:|---:|---:|---|---:|---:|---:|",
    ]
    for tier, measurements in metrics.items():
        if tier == "quality":
            continue
        size = sizes[tier]
        vecs = size.get("distinct_vectors", size.get("vector_hashes"))
        for key, measurement in measurements.items():
            arm, concurrency = key.split(":")
            report.append(
                f"| {tier} | {size['raw']} | {size['eligible']} | {size['chunks']} | {vecs} | "
                f"{concurrency} | {arm} | {measurement['successes']}/{measurement['requests']} | "
                f"{measurement['successful_qps']:.3f} | "
                f"{measurement['service_latency_ms']['p95']:.1f} |"
            )
    report += [
        "",
        "All listed queries used the pinned local models. No generative calls were made.",
        "100K/1M historical revision fixtures reuse verified projections. They test "
        "repeated-content storage and broad authorization. Quality uses synthetic cases.",
    ]
    (output / "report.md").write_text("\n".join(report) + "\n")


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("root", type=Path)
    args.add_argument("output", type=Path)
    args.add_argument("quality", type=Path)
    args.add_argument("--scale", action="append", nargs=2, metavar=("TIER", "RESULT"))
    ns = args.parse_args()
    write_report(ns.root, ns.output, ns.quality, {k: Path(v) for k, v in (ns.scale or [])})
