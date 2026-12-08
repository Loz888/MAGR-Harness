"""Compare identical authorized requests against exact pgvector and the requested ANN path."""

import argparse
import json
import time
from pathlib import Path
from uuid import UUID

from build import dump, environment, read, sha, source_digest

from mgar_v3.memory.hybrid import IndexService


def compare(directory, result, sample_count, current_commits=False):
    result.mkdir(parents=True, mode=0o700, exist_ok=False)
    settings = environment(directory)
    service = IndexService(settings)
    manifest = read(directory / "manifest.json")
    generation = read(directory / "generation.json")["generation"]
    capacity = manifest.get("capacity_only", False)
    cases = (directory / "cases.jsonl").read_bytes()
    if sha(cases) != manifest["cases_sha256"]:
        raise ValueError("Cases changed")
    digest = source_digest()
    eligible = [q for line in cases.splitlines() if (q := json.loads(line))["split"] == "dev"]
    if not 0 < sample_count <= len(eligible):
        raise ValueError("Expected a bounded, nonempty development sample")
    # Uniform deterministic sample includes multiple independent task families.
    queries = [eligible[(i * len(eligible)) // sample_count] for i in range(sample_count)]
    rows = []
    with (result / "raw.jsonl").open("x", buffering=1) as log:
        for query in queries:
            comparisons = {}
            for path in ("exact", "ann"):
                begin = time.monotonic()
                response = service.search_engineering(
                    query["query"],
                    16,
                    mode="dense",
                    dense_path=path,
                    execution_mode="fixture",
                    include_unknown=True,
                    candidate_k=16,
                    kinds=["semantic", "episodic"],
                    commit=query["commit"],
                    current_only=current_commits or not capacity,
                    evaluation_generation=UUID(generation) if capacity else None,
                )
                if response["generation_id"] != generation or response["actual_mode"] != "dense":
                    raise ValueError("Generation or mode drift during dense comparison")
                comparisons[path] = dict(
                    actual=response["dense_path"],
                    seconds=time.monotonic() - begin,
                    chunks=response["dense_chunk_ids"],
                )
            exact = {tuple(v) for v in comparisons["exact"]["chunks"]}
            ann = {tuple(v) for v in comparisons["ann"]["chunks"]}
            row = dict(
                case=query["id"],
                family=query["family"],
                results=comparisons,
                exact_count=len(exact),
                overlap=len(exact & ann),
            )
            rows.append(row)
            print(json.dumps(row), file=log)
    true_ann = [r for r in rows if r["results"]["ann"]["actual"] == "ann"]
    denominator = sum(r["exact_count"] for r in true_ann)
    summary = dict(
        generation=generation,
        source_digest=digest,
        end_source_digest=source_digest(),
        signature=manifest["bge_signature"],
        queries=len(rows),
        actual_ann_queries=len(true_ann),
        exact_fallback_queries=len(rows) - len(true_ann),
        matched_chunks=sum(r["overlap"] for r in true_ann),
        expected_chunks=denominator,
        candidate_recall=(
            sum(r["overlap"] for r in true_ann) / denominator if denominator else None
        ),
        candidate_k=16,
        current_only=current_commits or not capacity,
        driver_sha256=sha(Path(__file__).read_bytes()),
        generative_calls=0,
    )
    dump(result / "comparison.json", summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--sample", type=int, default=12)
    parser.add_argument(
        "--current-commits",
        action="store_true",
        help="Use each original frozen commit even in the historical revision capacity tiers.",
    )
    arguments = parser.parse_args()
    compare(arguments.directory, arguments.out, arguments.sample, arguments.current_commits)
