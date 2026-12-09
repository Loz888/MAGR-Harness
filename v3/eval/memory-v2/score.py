"""Score frozen labels without parameter fitting. Retain every query and both chunk rankings."""

import argparse
import hashlib
import json
import math
import os
import random
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

from build import environment
from corpus import dump

from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.store import MemoryStore
from mgar_v3.rag.bge import BGEClient


def metrics(rank, ids):
    relevant = set(ids)
    dcg = sum(1 / math.log2(i + 2) for i, key in enumerate(rank[:10]) if key in relevant)
    ideal = sum(1 / math.log2(i + 2) for i in range(min(len(ids), 10)))
    return {
        "recall20": len(relevant.intersection(rank[:20])) / len(ids) if ids else None,
        "mrr10": next((1 / (i + 1) for i, key in enumerate(rank[:10]) if key in relevant), 0),
        "ndcg10": dcg / ideal if ideal else None,
    }


def quality(out, results):
    s = environment(out)
    gen = UUID(json.loads((out / "generation.json").read_text())["generation"])
    questions = json.loads((out / "queries.json").read_text())
    docs = json.loads((out / "corpus.json").read_text())
    frozen = json.loads((out / "freeze.json").read_text())
    assert all(
        hashlib.sha256((out / name).read_bytes()).hexdigest() == h for name, h in frozen.items()
    )
    dev = {q["family"] for q in questions if q["split"] == "dev"}
    holdout = {q["family"] for q in questions if q["split"] == "holdout"}
    assert len(dev) == len(holdout) == 30 and not dev.intersection(holdout)
    env = {
        **os.environ,
        "PYTHONPATH": str(out / "audit/v3/src"),
        "MGAR_V3_REPOSITORY": s.repository,
        "MGAR_V3_PROJECT_ID": s.project_id,
        "MGAR_V3_LOCAL_ACTOR": s.local_actor,
        "MGAR_V3_ALLOWED_ACTORS": json.dumps(s.allowed_actors),
        "MGAR_V3_DATABASE_URL": s.database_url.get_secret_value(),
        "MGAR_V3_LOCAL_TOKEN": "x" * 32,
    }
    if not (out / "baseline-ranks.jsonl").exists():
        subprocess.run(
            [sys.executable, str(Path(__file__).with_name("baseline.py")), str(out)],
            check=True,
            env=env,
        )
    old = {
        q["id"]: q["ranks"]
        for q in map(json.loads, (out / "baseline-ranks.jsonl").read_text().splitlines())
    }
    assert len(old) == 120
    service = IndexService(s)
    manifest = json.loads((out / "generation-manifest.json").read_text())
    chunks = {d["memory_id"]: len(d["chunk_hashes"]) for d in manifest["documents"]}
    answers = []
    with (results / "retrieval-results.jsonl").open("x", buffering=1) as rows:
        for q in questions:
            opts = {
                **q["scope"],
                "evaluation_generation": gen,
                "top_k": 20,
                "kinds": ["episodic", "semantic", "procedural"],
                "candidate_k": 100,
                "include_unknown": True,
            }
            ranks = {"A": old[q["id"]]}
            details = {}

            def run(mode, path="auto", q=q, opts=opts):
                res = service.search_engineering(q["query"], mode=mode, dense_path=path, **opts)
                if res["mode"] != mode or res["document_embeddings_computed_online"] != 0:
                    raise ValueError(f"Unexpected degradation for {q['id']}")
                return res

            for arm, mode in (("B", "bm25"), ("C", "dense"), ("D", "hybrid")):
                res = run(mode)
                ranks[arm] = [str(hit["memory_id"]) for hit in res["hits"]]
                details[arm] = res["hits"]
            exact = run("dense", "exact")
            approx = run("dense", "ann")
            eligible_chunks = sum(
                chunks[d["id"]]
                for d in docs
                if not q["scope"]
                or (q["scope"]["scope"] == d["scope"] and d["commit"] == q["scope"]["commit"])
            )
            a = list(map(tuple, exact["dense_chunk_ids"][:20]))
            b = list(map(tuple, approx["dense_chunk_ids"][:20]))
            denominator = min(eligible_chunks, 20)
            assert len(a) == denominator
            ann = len(set(a).intersection(b)) / denominator if denominator else None
            row = {
                **q,
                "ranks": ranks,
                "metrics": {arm: metrics(rank, q["relevant"]) for arm, rank in ranks.items()},
                "scores": details,
                "ann20": ann,
                "exact_chunks": a,
                "candidate_chunks": b,
                "dense_path": approx["dense_path"],
                "eligible_chunks": eligible_chunks,
                "ann_denominator": denominator,
                "denominator": len(q["relevant"]),
            }
            print(json.dumps(row, ensure_ascii=False, default=str), file=rows)
            answers.append(row)
    summary = {}
    for split in ("dev", "holdout"):
        subset = [x for x in answers if x["split"] == split]
        summary[split] = {
            arm: {
                m: statistics.mean(x["metrics"][arm][m] for x in subset)
                for m in ("recall20", "mrr10", "ndcg10")
            }
            for arm in "ABCD"
        }
        summary[split]["by_filter"] = {}
        for label, filtered in (("all", False), ("commit", True)):
            group = [x for x in subset if bool(x["scope"]) == filtered]
            subset_ann = [x["ann20"] for x in group if x["dense_path"] == "ann"]
            summary[split]["by_filter"][label] = {
                "queries": len(group),
                "ann_queries": len(subset_ann),
                "ann_mean": statistics.mean(subset_ann) if subset_ann else None,
                "exact_fallback": len(group) - len(subset_ann),
            }
        families = sorted({q["family"] for q in subset})
        for m in ("recall20", "ndcg10"):
            diffs = {
                f: statistics.mean(
                    x["metrics"]["D"][m] - x["metrics"]["B"][m] for x in subset if x["family"] == f
                )
                for f in families
            }
            rng = random.Random(20261207)
            draws = sorted(
                statistics.mean(diffs[rng.choice(families)] for _ in families) for _ in range(1000)
            )
            summary[split][m + "_minus_bm25_ci95"] = [draws[24], draws[974]]
    hold = summary["holdout"]
    judged = [x for x in answers if x["dense_path"] == "ann"]
    summary["gates"] = {
        "business_retrieval": all(
            hold["D"][m] >= hold["B"][m] - 0.02 for m in ("recall20", "ndcg10")
        ),
        "ann": len(judged) == len(answers) and statistics.mean(x["ann20"] for x in judged) >= 0.95,
    }
    dump(results / "retrieval-summary.json", summary)
    if not all(summary["gates"].values()):
        raise SystemExit("Frozen retrieval gate failed. See retrieval-summary.json")


class ProfileIndex(IndexService):
    def __init__(self, settings):
        super().__init__(settings)
        self.trace = threading.local()
        self.encoder = TimedEncoder(settings, self)

    def measure(self, name, fn, *args):
        before = time.perf_counter()
        result = fn(*args)
        self.trace.row[name] = (time.perf_counter() - before) * 1000
        return result

    def _bm25(self, *args):
        return self.measure("bm25", super()._bm25, *args)

    def _dense(self, *args):
        return self.measure("dense", super()._dense, *args)

    def _fuse(self, *args):
        return self.measure("rrf", super()._fuse, *args)


class TimedEncoder(BGEClient):
    def __init__(self, settings, owner):
        super().__init__(settings)
        self.owner = owner

    def encode_queries(self, texts):
        return self.owner.measure("encoding", super().encode_queries, texts)

    def encode_documents(self, texts):
        raise AssertionError("Online document encoding")


def performance(out, results):
    s = environment(out)
    gen = UUID(json.loads((out / "generation.json").read_text())["generation"])
    queries = json.loads((out / "queries.json").read_text())
    service, store = ProfileIndex(s), MemoryStore(s)
    active = service.status().get("generation_id") == gen
    requested = None if active else gen

    def run(q):
        row = {}
        service.trace.row = row
        begin = time.perf_counter()
        res = service.search_engineering(
            q["query"],
            top_k=8,
            evaluation_generation=requested,
            mode="hybrid",
            kinds=["episodic", "semantic", "procedural"],
            candidate_k=100,
            include_unknown=True,
            **q["scope"],
        )
        if res["generation_id"] != str(gen):
            raise ValueError("Active generation changed during measurement")
        if res["mode"] != "hybrid":
            raise ValueError(res["degraded_reason"])
        start = time.perf_counter()
        for hit in res["hits"]:
            record = store.get(hit["memory_id"])
            service.cas.read(record.summary_hash)
        row["parent_fetch"] = (time.perf_counter() - start) * 1000
        row["end_to_end"] = (time.perf_counter() - begin) * 1000
        return {"id": q["id"], "dense_path": res["dense_path"], "ms": row}

    summary = {
        "sample_unit": "request",
        "context_limit": 8,
        "temperature": "warm worker",
        "generation": str(gen),
        "pointer": "active" if active else "evaluation_only",
        "platform": os.uname().machine,
        "cpu_count": os.cpu_count(),
        "concurrency": {},
    }
    for workers in (1, 10):
        with ThreadPoolExecutor(max_workers=workers) as pool:
            measured = list(pool.map(run, queries[:30]))
        dump(results / f"performance-{workers}.json", measured)
        summary["concurrency"][workers] = {
            "n": len(measured),
            "paths": sorted({r["dense_path"] for r in measured}),
        }
        for metric in measured[0]["ms"]:
            vals = sorted(r["ms"][metric] for r in measured)
            summary["concurrency"][workers][metric] = {
                f"p{p}": vals[math.ceil(len(vals) * p / 100) - 1] for p in (50, 95, 99)
            }
    dump(results / "performance.json", summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("quality", "performance"))
    parser.add_argument("out", type=Path)
    parser.add_argument("results", type=Path)
    args = parser.parse_args()
    args.results.mkdir(parents=True, exist_ok=False)
    {"quality": quality, "performance": performance}[args.mode](args.out.resolve(), args.results)
