"""Compare each full-suite JUnit with its exact, disjoint pytest selection."""

import argparse
import hashlib
import json
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def junit_key(node: str) -> tuple[str, str]:
    # Parameter IDs may themselves contain :: (for example, IPv6 hosts).
    test_path, bracket, parameters = node.partition("[")
    module, *classes, test = test_path.split("::")
    return ".".join(
        [module.removesuffix(".py").replace("/", "."), *classes]
    ), test + bracket + parameters


def audit(directory: Path, public_selection: Path | None = None) -> dict:
    manifest = json.loads((directory / "manifest.json").read_bytes())
    targets = json.loads((directory / "targets.json").read_bytes())
    nodes = [
        line
        for line in (directory / "collected.log").read_text().splitlines()
        if line.startswith("tests/") and "::" in line
    ]
    by_key = {junit_key(node): node for node in nodes}
    if len(nodes) != len(by_key) or len(nodes) != targets["unique_collected"]:
        raise ValueError("Incomplete or duplicate collection")
    collection_sha = hashlib.sha256(
        ("\n".join(sorted(nodes)) + "\n").encode()
    ).hexdigest()
    if public_selection:
        public = json.loads(public_selection.read_bytes())
        if (
            manifest["commit"]
            not in (
                public["source_commit"],
                *public.get("additional_commits_with_identical_selection", []),
            )
            or public["sorted_collection_sha256"] != collection_sha
            or public["original_targets_sha256"] != sha(directory / "targets.json")
            or public["isolated"] != targets["isolated_nodes"]
            or public["modules_per_bulk_shard"] != targets["shards"]
            or public["expected_bulk_counts"] != targets["counts"]
            or public["unique_collected"] != len(nodes)
        ):
            raise ValueError("Execution differs from the public selection")
    isolated = set(targets["isolated_nodes"])
    groups = {"isolated": isolated}
    for index, modules in enumerate(targets["shards"], 1):
        group = {
            n for n in nodes if n not in isolated and n.partition("::")[0] in modules
        }
        if len(group) != targets["counts"][index - 1]:
            raise ValueError(f"Unexpected node count in shard {index}")
        groups[f"shard-{index}"] = group
    total = Counter()
    files = {}
    seen = set()
    failures = []
    for group_name, selected in groups.items():
        file = directory / (group_name + ".xml")
        actual = []
        counts = Counter()
        for case in ET.parse(file).iter("testcase"):
            node = by_key[(case.attrib["classname"], case.attrib["name"])]
            actual.append(node)
            outcome = next(
                (
                    tag
                    for tag in ("error", "failure", "skipped")
                    if case.find(tag) is not None
                ),
                "passed",
            )
            counts[outcome] += 1
            if outcome != "passed":
                failures.append({"node": node, "outcome": outcome})
        if (
            set(actual) != selected
            or len(actual) != len(selected)
            or seen.intersection(actual)
        ):
            raise ValueError(
                f"Missing, unexpected or duplicate JUnit node in {file.name}"
            )
        total.update(counts)
        seen.update(actual)
        files[file.name] = {
            "cases": len(actual),
            "counts": dict(counts),
            "sha256": sha(file),
        }
    if seen != set(nodes):
        raise ValueError("JUnit union differs from pytest collection")
    summary = json.loads((directory / "summary.json").read_bytes())
    if (
        summary["commit"] != manifest["commit"]
        or summary["cases"] != len(nodes)
        or summary["source_unchanged"] is not True
    ):
        raise ValueError("Runner summary or frozen source mismatch")
    success = not failures and all(code == 0 for code in summary["exit_codes"])
    return {
        "commit": manifest["commit"],
        "status": "PASS" if success else "FAIL",
        "unique_nodes": len(nodes),
        "counts": dict(total),
        "failed_or_skipped_nodes": failures,
        "source_unchanged": True,
        "collection_sha256": collection_sha,
        "junit": files,
        "summary_sha256": sha(directory / "summary.json"),
        "private_directory": directory.name,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--selection", type=Path)
    args = parser.parse_args()
    result = audit(args.directory, args.selection)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
