"""Inspect equal pgvector distances at the exact boundary in a fixed ANN comparison."""

import argparse
import json
import sys
from pathlib import Path


def audit(directory, comparison, output):
    sys.path.insert(0, str(Path.cwd() / "eval/memory-experiment"))
    import psycopg
    from build import dump, environment, read, sha

    from mgar_v3.rag.bge import BGEClient

    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    manifest = read(directory / "manifest.json")
    cases = (directory / "cases.jsonl").read_bytes()
    if sha(cases) != manifest["cases_sha256"]:
        raise ValueError("Frozen queries changed")
    queries = {q["id"]: q["query"] for line in cases.splitlines() if (q := json.loads(line))}
    reference = read(comparison / "comparison.json")
    settings = environment(directory)
    encoder = BGEClient(settings)
    if encoder.signature != reference["signature"]:
        raise ValueError("Encoder signature differs from the actual ANN measurement")
    tolerance = 1e-7
    rows = []
    with psycopg.connect(settings.database_url.get_secret_value()) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        for line in (comparison / "raw.jsonl").read_text().splitlines():
            pair = json.loads(line)
            if pair["results"]["ann"]["actual"] != "ann":
                continue
            exact = {tuple(c) for c in pair["results"]["exact"]["chunks"]}
            ann = {tuple(c) for c in pair["results"]["ann"]["chunks"]}
            keys = sorted(exact | ann)
            if not exact:
                continue
            batch = encoder.encode_queries([queries[pair["case"]]])
            distance = db.execute(
                "SELECT c.memory_id,c.ordinal,c.embedding <=> %s::vector FROM "
                "unnest(%s::uuid[],%s::integer[]) key(memory_id,ordinal) JOIN "
                "knowledge.memory_search_chunks c USING(memory_id,ordinal) "
                "WHERE c.generation_id=%s",
                (
                    json.dumps(batch.vectors[0]),
                    [a for a, _ in keys],
                    [b for _, b in keys],
                    reference["generation"],
                ),
            ).fetchall()
            found = {(str(id_), ordinal): float(value) for id_, ordinal, value in distance}
            if found.keys() != set(keys):
                raise ValueError("Measured generation membership changed")
            boundary = max(found[k] for k in exact)
            rows.append(
                dict(
                    case=pair["case"],
                    exact=len(exact),
                    id_matches=len(exact & ann),
                    distance_qualified=sum(found[k] <= boundary + tolerance for k in ann),
                    exact_at_boundary=sum(abs(found[k] - boundary) <= tolerance for k in exact),
                    ann_at_boundary=sum(abs(found[k] - boundary) <= tolerance for k in ann),
                    boundary=boundary,
                )
            )
    denominator = sum(r["exact"] for r in rows)
    dump(
        output / "ties.json",
        dict(
            stage="Post-hoc distance diagnostic, reported separately from strict ID recall",
            source_comparison_sha256=sha((comparison / "raw.jsonl").read_bytes()),
            runner_sha256=sha(Path(__file__).read_bytes()),
            generation=reference["generation"],
            tolerance=tolerance,
            queries=len(rows),
            expected_chunks=denominator,
            id_matches=sum(r["id_matches"] for r in rows),
            distance_qualified=sum(r["distance_qualified"] for r in rows),
            raw=rows,
            generative_calls=0,
        ),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("comparison", type=Path)
    p.add_argument("out", type=Path)
    a = p.parse_args()
    audit(a.directory.resolve(), a.comparison.resolve(), a.out.resolve())
