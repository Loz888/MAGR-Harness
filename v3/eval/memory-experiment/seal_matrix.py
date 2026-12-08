"""Join frozen primary, supplemental and profiling receipts without rerunning retrieval."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

TIERS = ("1k", "10k", "100k", "1m")
ARMS = ("bm25", "dense", "hybrid", "hybrid_rerank")
RECEIPTS = {
    "acceptance.json",
    "build.json",
    "build-progress.jsonl",
    "cases.jsonl",
    "checks.json",
    "comparison.json",
    "corpus.json",
    "failures.md",
    "generation-manifest.json",
    "generation.json",
    "host.jsonl",
    "independent-audit.json",
    "independent_review.md",
    "intervals.json",
    "manifest.json",
    "metrics.json",
    "model-times.jsonl",
    "oracle.json",
    "pg-settings.json",
    "raw.jsonl",
    "resources.json",
    "scope.json",
    "source-files.json",
    "ties.json",
}


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def checksum(path):
    with path.open("rb") as inp:
        return hashlib.file_digest(inp, "sha256").hexdigest()


def validate_quality(path, digest, cases):
    manifest = read(path / "manifest.json")
    acceptance = read(path / "acceptance.json")
    if manifest.get("source_digest", manifest.get("runtime_source_digest")) != digest:
        raise ValueError(f"Different measured runtime in {path.name}")
    stable = (
        acceptance.get("stable_source")
        or acceptance.get("source_stable")
        or acceptance.get("same_runtime_source")
    )
    if not stable or checksum(path / "cases.jsonl") != cases:
        raise ValueError(f"Unstable source or different cases in {path.name}")

    keys = [
        (row.get("arm", row.get("mode")), row["case"])
        for row in map(json.loads, (path / "raw.jsonl").read_text().splitlines())
    ]
    expected = {
        (arm, row["id"])
        for arm in ARMS
        for row in map(json.loads, (path / "cases.jsonl").read_text().splitlines())
    }
    if set(keys) != expected or len(keys) != len(expected):
        raise ValueError(f"Missing or repeated case/arm requests in {path.name}")
    return manifest


def source_index(root, directories, extra):
    index = {}
    for group, directory in directories.items():
        paths = [
            file
            for file in directory.iterdir()
            if file.is_file() and (file.name in RECEIPTS or file.name.startswith("schema-"))
        ]
        index[group] = {str(file.relative_to(root)): checksum(file) for file in sorted(paths)}
    index["provenance"] = {str(path.relative_to(root)): checksum(path) for path in sorted(extra)}
    return index


def main(root, measured_v3, candidate, output, extra_files):
    root, output = root.resolve(), output.resolve()
    primary = root / f"official-quality-{candidate}"
    scale = {tier: root / f"official-performance-{tier}-{candidate}" for tier in TIERS}
    more = {
        "top10": root / f"official-top10-{candidate}",
        "quality-10k": root / f"official-quality-10k-{candidate}",
        "top10-10k": root / f"official-top10-10k-{candidate}",
        **{f"quality-{t}": root / f"official-quality-{t}-{candidate}" for t in TIERS[2:]},
    }
    primary_manifest = read(primary / "manifest.json")
    digest, cases = primary_manifest["source_digest"], primary_manifest["cases_sha256"]
    supplemental = {tag: validate_quality(path, digest, cases) for tag, path in more.items()}
    validate_quality(primary, digest, cases)
    expected_tier = {"top10": "1k", "top10-10k": "10k", **{f"quality-{t}": t for t in TIERS[1:]}}
    for tag, mf in supplemental.items():
        tier = read(scale[expected_tier[tag]] / "manifest.json")
        bge = mf.get("bge", mf.get("bge_signature", mf.get("model_signature")))
        observed = (
            bge,
            mf.get("reranker", mf.get("reranker_signature")),
            mf.get("reranker_min_logit", mf.get("logit")),
            mf["generation"],
            mf.get("budget_k", mf.get("candidate_k")),
            mf.get("top_k", mf.get("requested_top_k")),
        )
        cutoff = 5 if tag == "quality-10k" else 10
        expected = (
            tier["bge"],
            tier["reranker"],
            tier["reranker_min_logit"],
            tier["generation"],
            tier["budget_k"],
            cutoff,
        )
        if observed != expected:
            raise ValueError(
                f"Model, threshold, scope, candidate budget or cutoff changed in {tag}"
            )
    for mf in [
        primary_manifest,
        *supplemental.values(),
        *(read(p / "manifest.json") for p in scale.values()),
    ]:
        calls = mf.get(
            "model_calls_generative", mf.get("generative_calls", mf.get("actual_generative_calls"))
        )
        if calls != 0 or mf.get("cost_micros", mf.get("paid_cost")) != 0:
            raise ValueError("Missing or nonzero cost or generative call count")
    cmd = [sys.executable, "eval/memory-experiment/report.py", str(root), str(output), str(primary)]
    for tier, path in scale.items():
        cmd.extend(["--scale", tier, str(path)])
    subprocess.run(cmd, cwd=measured_v3, check=True)

    metrics = read(output / "metrics.json")
    results = read(output / "acceptance.json")
    summary = [
        "",
        "## Supplemental held-out results",
        "",
        "| Experiment and cutoff | Arm | R | P | MRR | nDCG | False returns | Scope errors |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    with (output / "raw.jsonl").open("a") as out, (output / "failures.md").open("a") as failures:
        for tag, path in more.items():
            metrics[tag] = read(path / "metrics.json")
            with (path / "raw.jsonl").open() as inp:
                for line in inp:
                    out.write(
                        json.dumps({"run": tag, **json.loads(line)}, ensure_ascii=False) + "\n"
                    )
            failures.write(f"\n## {tag}\n\n" + (path / "failures.md").read_text() + "\n")
            cutoffs = (
                (5, 10)
                if tag in ("quality-100k", "quality-1m")
                else ((10,) if tag.startswith("top10") else (5,))
            )
            for arm in ARMS:
                val = metrics[tag][f"{arm}:holdout"]
                for k in cutoffs:
                    score = " | ".join(
                        f"{val[f'{metric}{k}']:.5f}"
                        for metric in ("recall", "precision", "mrr", "ndcg")
                    )
                    false = val.get("false_returns", val.get(f"false_returns{k}"))
                    summary.append(
                        f"| {tag} @{k} | {arm} | {score} | {false}/{val['empty']}"
                        f" | {val['unauthorized']} |"
                    )

    dirs = {"quality": primary, **scale, **more}
    for tier, path in scale.items():
        dirs["data-" + tier] = root / ("final-" + tier)
        dirs["profile-" + tier] = root / (path.name + "-resources")
        for kind in ("ann", "ties", "ann-current", "ties-current", "oracle"):
            directory = root / f"official-{kind}-{tier}-{candidate}"
            if directory.is_dir():
                dirs[f"{kind}-{tier}"] = directory
    dirs["authorization"] = root / f"official-security-{candidate}"
    index = source_index(root, dirs, extra_files)
    write(output / "source-index.json", index)
    manifest = read(output / "manifest.json")
    manifest.update(
        supplementary=supplemental,
        runner_sha256=checksum(Path(__file__)),
        source_index="source-index.json",
        source_index_sha256=checksum(output / "source-index.json"),
        question_authorship="implementation author; no independent expert labels",
        model_calls_generative=0,
        paid_cost=0,
    )
    write(output / "manifest.json", manifest)
    metrics["quality_intervals"] = {
        tag: read(path / "intervals.json") for tag, path in {"quality": primary, **more}.items()
    }
    write(output / "metrics.json", metrics)
    results["supplemental_receipts"] = {
        tag: read(path / "acceptance.json") for tag, path in more.items()
    }
    results["secondary_quality_10k"] = (
        "PASS" if metrics["quality-10k"]["hybrid_rerank:holdout"]["pass"] else "FAIL"
    )
    results["customer_migration"] = "NOT_RUN"
    write(output / "acceptance.json", results)
    summary += [
        "",
        "100K/1M use complete historical-version indexes with repeated projections. "
        "The supplemental queries request only authorized, current commit records. "
        "Their @5 is the prefix of a real @10 request. The 1K/10K cutoffs each have "
        "independent requests. Failure, downgrade and scope errors receive zero positive "
        "credit at both large physical scales. Synthetic cases have no independent SME labels.",
        "",
        "See source-index.json for individual receipts, negative probes, confidence "
        "intervals, exact reference measurements, resource costs and diagnostic failures.",
    ]
    reviews = [
        (tag, path / "independent_review.md")
        for tag, path in dirs.items()
        if (path / "independent_review.md").is_file()
    ]
    if reviews:
        lines = [
            "# Index of independently authored reviews",
            "",
            "Each link gives the reviewer's own scope, method and limitations.",
            "",
        ]
        for tag, file in reviews:
            lines.append(f"- [{tag}]({os.path.relpath(file, output)})")
        (output / "independent_review.md").write_text("\n".join(lines) + "\n")
    with (output / "report.md").open("a") as report:
        report.write("\n".join(summary) + "\n")
    for path in (primary, *scale.values(), *more.values()):
        pointer = path / "report.md"
        if not pointer.exists():
            relative = os.path.relpath(output, path)
            pointer.write_text(
                f"# {path.name}\n\n[Measured results]({relative}/report.md) "
                f"and [SHA256 source receipts]({relative}/source-index.json).\n"
            )
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("measured_v3", type=Path)
    parser.add_argument("candidate")
    parser.add_argument("output", type=Path)
    parser.add_argument("--extra-list", type=Path, help="One root-relative evidence path per line")
    args = parser.parse_args()
    extra = (
        []
        if not args.extra_list
        else [
            args.root.resolve() / line for line in args.extra_list.read_text().splitlines() if line
        ]
    )
    print(main(args.root, args.measured_v3, args.candidate, args.output, extra))
