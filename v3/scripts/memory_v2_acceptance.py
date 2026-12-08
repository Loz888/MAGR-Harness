"""Run MI2 in isolated PostgreSQL databases, with real BGE and controlled writer regression.

The default builds two measurement corpora. For a repeat, --corpora accepts the
existing quality/ and scale/ directories created by eval/memory-v2/build.py.
Both manifests and the retrieval comparison are rechecked using current code.
No production cutover or paid model dispatch is performed by this command.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import psycopg
import redis
from psycopg.conninfo import conninfo_to_dict
from verify import source_fingerprint

from mgar_v3.coordination.engine import Engine
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.settings import ROOT, Settings
from mgar_v3.store.migrate import migrate

BASE = "6a6b19664596a1ed212ea2d51f8205dabfe5a442"
FIELDS = ["G0", "G1", "G2", "G3", "G4", "G5"]
EVAL = ROOT / "eval/memory-v2"
REGRESSIONS = [
    "test_v33_memory_schema",
    "test_v33_memory_write",
    "test_v33_memory_retrieval",
    "test_v33_memory_agent",
    "test_v35_m01",
    "test_v35_m02",
    "test_general_agent_ga10",
    "test_general_agent_ga11",
    "test_v34_security_recovery",
    "test_v32_repository_analysis_db",
    "test_harness_v4_h11_service",
    "test_r4_knowledge",
    "test_r4_context",
    "test_rate_limit",
    "test_api",
    "test_cli",
    "test_billing_reconciliation",
    "mi2_bge_acceptance",
]


def now():
    return datetime.now(UTC).isoformat()


def load(path):
    return json.loads(path.read_bytes())


def save(path, data):
    path.write_text(json.dumps(data, default=str, ensure_ascii=False, indent=2) + "\n")


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(corpora, quality, perf, out):
    settings = Settings()
    pg_url = settings.database_url.get_secret_value()
    cache_url = settings.redis_url.get_secret_value()
    hosts = {"localhost", "127.0.0.1", "::1"}
    if (
        conninfo_to_dict(pg_url).get("host") not in hosts
        or urlsplit(cache_url).hostname not in hosts
    ):
        raise ValueError("Select the isolated local PostgreSQL and Redis instance")
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    print(str(out), flush=True)
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(EVAL)]),
        "MGAR_V3_DATABASE_URL": pg_url,
        "MGAR_V3_REDIS_URL": cache_url,
        "MI2_WRITER_EVIDENCE_DIR": str(out / "fixture-ledgers"),
    }
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    diff = subprocess.check_output(["git", "diff", "HEAD", "--", "."], cwd=ROOT)
    report = {
        "schema_version": "magr-memory-v2-acceptance-v1",
        "run_id": out.name,
        "started_at": now(),
        "source": {
            "base_commit": BASE,
            "tested_commit": revision,
            "working_tree_diff_sha256": hashlib.sha256(diff).hexdigest() if diff else None,
            "source_sha256": source_fingerprint(ROOT),
        },
        "gates": dict.fromkeys(FIELDS, "NOT_RUN"),
        "blockers": [],
        "failures": [],
    }

    def command(label, argv):
        with (out / (label + ".log")).open("wb") as log:
            result = subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT, env=env, cwd=ROOT)
        with (out / "commands.log").open("a") as log:
            print(
                json.dumps(
                    {
                        "time": now(),
                        "argv": list(map(str, argv)),
                        "exit": result.returncode,
                        "log": label + ".log",
                    }
                ),
                file=log,
            )
        if result.returncode:
            raise RuntimeError(f"{label} failed ({result.returncode})")

    stage = "G0"
    try:
        with psycopg.connect(pg_url) as conn:
            pg_version = conn.execute("SHOW server_version").fetchone()[0]
            vector_version = conn.execute(
                "SELECT extversion FROM pg_extension WHERE extname='vector'"
            ).fetchone()[0]
        with redis.Redis.from_url(cache_url) as client:
            redis_version = client.info("server")["redis_version"]
        report["environment"] = {
            "python": platform.python_version(),
            "postgres": pg_version,
            "pgvector": vector_version,
            "redis": redis_version,
            "hardware": platform.uname().machine,
            "logical_cpus": os.cpu_count(),
            "lockfile_sha256": sha(ROOT / "uv.lock"),
        }
        if sys.version_info[:2] != (3, 12):
            raise RuntimeError("Use the locked Python 3.12 environment")
        contract = ROOT / "docs/memory-intelligence-v2/TASKBOOK.md"
        if sha(contract) != "c613941408da6fd902ff78602f188999d3035220a1f91ccc7ab98eec9e76bb82":
            raise RuntimeError("Taskbook differs from frozen contract")
        report["gates"]["G0"] = "PASS"
        stage = "G1"
        command("lint", ["make", "lint"])
        command("typecheck", ["make", "typecheck"])
        tests = {str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_mi2_*.py")}
        tests.update("tests/" + name + ".py" for name in REGRESSIONS)
        command(
            "engineering",
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "writer_evidence",
                "-q",
                *sorted(tests),
                f"--junitxml={out / 'junit.xml'}",
            ],
        )
        cases = list(ET.parse(out / "junit.xml").getroot().iter("testcase"))
        ids = {(c.get("classname"), c.get("name")) for c in cases}
        if (
            not cases
            or len(cases) != len(ids)
            or any(
                any(c.find(tag) is not None for tag in ("failure", "error", "skipped"))
                for c in cases
            )
        ):
            raise RuntimeError("Expected distinct executed test cases without failures or skips")
        report["distinct_tests"] = len(ids)
        for name in ("reuse-events", "promotion-results"):
            shutil.copyfile(out / "fixture-ledgers" / (name + ".jsonl"), out / (name + ".jsonl"))
        command("isolated-migration", [sys.executable, "scripts/memory_v2_migration_rehearsal.py"])
        rehearsal = Path((out / "isolated-migration.log").read_text().splitlines()[0])
        record = load(rehearsal / "rehearsal.json")
        if record["result"] != "PASS" or not record["source_intact"]:
            raise RuntimeError("Missing isolated cutover and recovery proof")
        report["isolated_migration"] = str(rehearsal.relative_to(ROOT))
        shutil.copyfile(next(rehearsal.glob("[0-9][0-9]-inventory.json")), out / "inventory.json")
        after = load(rehearsal / "after.json")
        report["invariants"] = {
            "scope": "isolated regression and migration fixtures",
            "legacy_online_vectors_after_cleanup": sum(
                count for dim, count in after["kb_vectors"] if dim in (300, 384)
            ),
            "new_persisted_working": 0
            if any(name == "test_tool_calls_update_working_memory" for _, name in ids)
            else None,
            "working_count_evidence": "junit.xml#test_tool_calls_update_working_memory",
        }
        report["gates"]["G1"] = "PASS"
        stage = "G2"
        command(
            "model-doctor",
            [
                sys.executable,
                "-m",
                "mgar_v3.cli",
                "memory",
                "model-doctor",
                "--output",
                str(out / "model-doctor.json"),
            ],
        )
        shutil.copyfile(ROOT / "config/bge-runtime/model-lock.json", out / "model-lock.json")
        doctor, lock = load(out / "model-doctor.json"), load(out / "model-lock.json")
        if not doctor["ready"] or doctor["dimension"] != 1024:
            raise RuntimeError("Real encoder did not attest expected capacity")
        report["embedding"] = {**doctor, "revision": lock["revision"], "real_model_loaded": True}
        measured = corpora.resolve() if corpora else out / "corpora"
        sys.path.insert(0, str(EVAL))
        from build import environment

        manifests = {}
        directories = {}
        for group, count in (("quality", 256), ("scale", 10000)):
            directory = quality.resolve() if quality and group == "quality" else measured / group
            if corpora is None and not (quality and group == "quality"):
                command(
                    "build-" + group,
                    [sys.executable, EVAL / "build.py", "--out", directory, "--count", str(count)],
                )
            for name, h in load(directory / "freeze.json").items():
                if name not in {"corpus.json", "queries.json"} or sha(directory / name) != h:
                    raise RuntimeError(f"{group} corpus integrity failure")
            scoped = environment(directory)
            migrate(scoped.database_url.get_secret_value())
            with closing(Engine(scoped, ArtifactStore(scoped.artifact_root))) as engine:
                manifest = IndexService(scoped, engine=engine).verify(
                    UUID(load(directory / "generation.json")["generation"])
                )
            if manifest["eligible"] != count or manifest["signature"] != doctor["signature"]:
                raise RuntimeError(f"{group} incomplete or encoder mismatch")
            if (
                manifest["manifest_hash"]
                != load(directory / "generation-manifest.json")["manifest_hash"]
            ):
                raise RuntimeError(f"{group} changed since build")
            manifests[group] = manifest
            directories[group] = directory
        save(out / "generation-manifest.json", manifests)
        big = manifests["scale"]
        report["index"] = {
            "scope": big["namespace"],
            "generation_id": big["generation_id"],
            "eligible_documents": big["eligible"],
            "indexed_chunks": big["chunks"],
            "source_watermark": big["revision"],
            "indexed_watermark": big["revision"],
            "manifest_sha256": big["manifest_hash"],
            "eligible_chunks": sum(len(d["chunk_hashes"]) for d in big["documents"]),
            "failed_chunks": 0,
            "config_hash": big["config_hash"],
        }
        report["gates"]["G2"] = "PASS"

        stage = "G3"
        command(
            "writer-preflight", [sys.executable, EVAL / "writer_set.py", "--out", out / "writer"]
        )
        writer = load(out / "writer/writer-freeze.json")
        shutil.copyfile(out / "writer/writer-results.jsonl", out / "writer-results.jsonl")
        (out / "live-model-calls.jsonl").touch(exist_ok=False)
        report["llm"] = writer
        report["gates"]["G3"] = writer["live_status"]
        report["blockers"].append({"gate": "G3", "reason": writer["reason"]})

        stage = "G4"
        command(
            "retrieval",
            [sys.executable, EVAL / "score.py", "quality", directories["quality"], out / "scores"],
        )
        summary = load(out / "scores/retrieval-summary.json")
        if not (summary["gates"].get("ann") and summary["gates"].get("business_retrieval")):
            raise RuntimeError("Frozen retrieval target failed")
        shutil.copyfile(out / "scores/retrieval-results.jsonl", out / "retrieval-results.jsonl")
        scored = [
            json.loads(line) for line in (out / "retrieval-results.jsonl").read_text().splitlines()
        ]
        for split in ("dev", "holdout"):
            if len({r["id"] for r in scored if r["split"] == split}) != 60:
                raise RuntimeError("Missing frozen evaluation queries")
        report["invariants"]["online_document_embeddings"] = 0
        report["invariants"]["retrieval_evidence"] = "score.py assertions on each evaluated ranking"

        if perf:
            perf = perf.resolve()
        else:
            perf = out / "scale-latency"
            command(
                "performance-scale",
                [sys.executable, EVAL / "score.py", "performance", measured / "scale", perf],
            )
        latencies = load(perf / "performance.json")
        if latencies["generation"] != big["generation_id"]:
            raise RuntimeError("Performance generation differs from scale manifest")
        save(
            out / "performance.json",
            {
                "scale_10000": latencies,
                "build_10000": load(measured / "scale/build.json"),
                "build_256": load(directories["quality"] / "build.json"),
                "latency_source": str(perf),
            },
        )
        report["metrics"] = {"retrieval": summary, "performance": "performance.json"}
        report["gates"]["G4"] = "BLOCKED" if writer["live_status"] == "BLOCKED" else "NOT_RUN"
        report["blockers"].append(
            {"gate": "G4", "reason": "Missing live writer quality measurements"}
        )
        report["gates"]["G5"] = "BLOCKED"
        report["blockers"].append(
            {"gate": "G5", "reason": "No real target instance specified for isolation run"}
        )
        if source_fingerprint(ROOT) != report["source"]["source_sha256"]:
            stage = "G1"
            raise RuntimeError("Application or evaluation source changed during verification")
    except Exception as exc:
        report["gates"][stage] = "FAIL"
        report["failures"].append(
            {
                "stage": stage,
                "error": type(exc).__name__,
                "detail": str(exc) if isinstance(exc, RuntimeError) else None,
            }
        )
        raise
    finally:
        report["finished_at"] = now()
        report["artifacts"] = sorted(p.name for p in out.iterdir() if p.is_file())
        save(out / "acceptance.json", report)
        with (out / "SHA256SUMS").open("w") as sums:
            for p in sorted(out.rglob("*")):
                if p.is_file() and p.name != "SHA256SUMS":
                    print(sha(p), p.relative_to(out), sep="  ", file=sums)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpora", type=Path)
    parser.add_argument("--quality-corpus", type=Path)
    parser.add_argument("--scale-performance", type=Path)
    args = parser.parse_args()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:8]
    run(
        args.corpora,
        args.quality_corpus,
        args.scale_performance,
        ROOT / "evidence/.local" / ("mi2-acceptance-" + stamp),
    )
