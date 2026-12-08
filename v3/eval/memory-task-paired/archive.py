"""Package completed fixtures using the experiment contract, preserving original byte streams."""

import argparse
import hashlib
import json
import math
import os
import platform
import subprocess
from collections import Counter
from pathlib import Path
from statistics import median

from reconcile import lines
from report import summarize

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(*args):
    return subprocess.check_output(["git", "-C", ROOT, *args])


def wilson(k, n):
    if not n:
        return None
    z = 1.959963984540054
    center = (k + z * z / 2) / (n + z * z)
    width = z * math.sqrt(k * (n - k) / n + z * z / 4) / (n + z * z)
    return [round(max(0.0, center - width), 6), round(min(1.0, center + width), 6)]


def package(path):
    initial = path / "manifest-at-execution.json"
    manifest = path / "manifest.json"
    if not initial.exists():
        os.link(manifest, initial)
    m = json.loads(initial.read_text())
    rows = lines(path / "tasks.jsonl")
    if not path.with_suffix(".xml").exists():
        raise ValueError("Wait for the independent run's terminal JUnit record")
    name = path.name
    service = "run-app" in name
    smoke = bool(m.get("smoke"))
    failed = [r for r in rows if not r["success"]]
    freeze_sha = "9e71076" if service and name.endswith("-01") else "72055af"
    if service:
        freeze_bytes = git("show", f"{freeze_sha}:v3/eval/memory-task-paired/run_app_freeze.json")
        assert hashlib.sha256(freeze_bytes).hexdigest() == m["case_freeze_sha256"]
        config = json.loads(freeze_bytes)
        cases = [
            {
                "id": "run-app-" + c["topic"],
                **c,
                "input": "Component "
                + c["topic"]
                + ". Run its declared HTTP service and verify readiness and cleanup.",
                "expected": config["judge"],
                "permissions": "scoped coding.execute, service source read and bound argv",
                "resources": config["budget"],
            }
            for c in config["cases"]
        ]
    else:
        freeze_bytes = (HERE / "freeze.json").read_bytes()
        expected = m.get("frozen_files", {}).get("freeze.json")
        if expected and hashlib.sha256(freeze_bytes).hexdigest() != expected:
            raise ValueError("Original case definition changed")
        config = json.loads(freeze_bytes)
        cases = [
            {
                **c,
                "expected": "Exact observed module path and expression"
                if c["kind"] == "inspect"
                else "Only target changed; native and hidden arithmetic checks passed",
                "permissions": "read current repository"
                if c["kind"] == "inspect"
                else "approved task-scoped edits and configured tests through the native sandbox",
            }
            for c in config["cases"][: 4 if smoke else None]
        ]
        cases.extend(
            {
                "id": "general-" + split,
                "split": split,
                "kind": "general",
                "input": "Verify the handbook's " + label,
                "expected": "GA05 accepts the pinned quotation and publishes the verified result",
                "permissions": "bound fixture document capture and verification",
            }
            for split, label in (("dev", "release notes"), ("holdout", "operating hours"))
            if not smoke or split == "dev"
        )
    with (path / "cases.jsonl").open("w") as out:
        for c in cases:
            out.write(
                json.dumps(
                    {
                        **c,
                        "arms": config["arms"],
                        "repetitions": 1,
                        "memory_token_budget": 512,
                        "provider_budget_usd": 0,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    raw = path / "raw.jsonl"
    if not raw.exists():
        os.link(path / "tasks.jsonl", raw)
    assert sha(raw) == sha(path / "tasks.jsonl")
    mode = "run_app.py" if service else "run.py"
    runtime = m["source_sha"]
    command = (
        (
            "MI2_PAIRED_SOURCE_SHA=" + runtime + " "
            if service or name == "task-pair-ef42813-02"
            else ""
        )
        + "eval/memory-task-paired/run_frozen.sh "
        + name
        + (" --run-app" if service else "")
    )
    enriched = {
        **m,
        "original_manifest": {"path": initial.name, "sha256": sha(initial)},
        "production_source_tree": git("rev-parse", runtime + ":v3/src").decode().strip(),
        "business_runtime_git_archive": not smoke,
        "measured_runtime_sha256": m.get("runtime_sha256"),
        "early_smoke_worktree_limit": "Full runtime fingerprint unavailable." if smoke else None,
        "data_sha256": hashlib.sha256(freeze_bytes).hexdigest(),
        "python_lock_sha256": hashlib.sha256(git("show", runtime + ":v3/uv.lock")).hexdigest(),
        "bge_model_lock_sha256": hashlib.sha256(
            git("show", runtime + ":v3/config/bge-runtime/model-lock.json")
        ).hexdigest(),
        "encoder_signature": m["index_manifest"]["signature"],
        "python": m.get("python", platform.python_version()),
        "python_value_origin": "captured" if m.get("python") else "same locked local environment",
        "cwd": "v3",
        "actual_launcher": command if not smoke else None,
        "actual_pytest_entry": "eval/memory-task-paired/" + mode,
        "early_smoke_invocation_note": "MI2_PAIR_SMOKE=1; full argv not retained."
        if smoke
        else None,
        "db": "isolated PostgreSQL with pgvector",
        "inference": "locked local BGE; controlled generation",
        "fee_usd": 0,
        "raw_alias": {"path": "raw.jsonl", "original": "tasks.jsonl", "sha256": sha(raw)},
    }
    # Atomic replacement leaves the captured manifest bytes at their hard link.
    tmp = path / "manifest-enriched.tmp"
    write(tmp, enriched)
    tmp.replace(manifest)
    metrics = summarize(rows)
    for key, c in metrics["cells"].items():
        sample = [r for r in rows if r["split"] + "/" + r["arm"] == key]
        ts = sorted(r["latency_s"] for r in sample if "latency_s" in r)
        c["success_rate"] = c["passed"] / c["tasks"]
        c["success_interval_95_wilson"] = wilson(c["passed"], c["tasks"])
        c["latency_median_seconds"] = median(ts) if ts else None
        c["latency_p95_nearest_rank_seconds"] = ts[math.ceil(len(ts) * 0.95) - 1] if ts else None
    metrics.update(
        numerators="passed; denominators=tasks in split and policy",
        interval_scope="95% Wilson by arm/split. Convenience fixtures only.",
        expected_strategy_runs=len(cases) * 4,
        actual_strategy_runs=len(rows),
    )
    write(path / "metrics.json", metrics)
    full = len(rows) == len(cases) * 4
    accepted = full and not failed
    write(
        path / "acceptance.json",
        {
            "scope": "Independent fixture strategy execution",
            "source_sha": runtime,
            "engineering_fixture": "PASS" if accepted else "FAIL",
            "real_encoder": "PASS"
            if (
                m["index_manifest"]["eligible"] == len(m["index_manifest"]["documents"]) == 40
                and m["index_manifest"]["dimension"] == 1024
                and m["index_manifest"]["signature"] == enriched["bge_model_lock_sha256"]
            )
            else "FAIL",
            "paired_fixture_task_effects": "PASS" if accepted else "INCOMPLETE",
            "live_business_quality": "NOT_RUN",
            "live_generation": "NOT_RUN",
            "business_data_migration": "NOT_RUN",
            "corpus_scaling": "NOT_RUN",
            "expected": len(cases) * 4,
            "observed": len(rows),
            "successes": len(rows) - len(failed),
            "token_counts": None,
            "external_cost_usd": 0,
        },
    )
    reason = Counter(r.get("reason") or r.get("feedback") or r["status"] for r in failed)
    wrong = sum(r.get("wrong_reference_used", False) for r in rows)
    missed = sum(
        not r.get("selected_reference_used", False)
        for r in rows
        if r["arm"] == "v2" and r["kind"] != "general" and r["success"]
    )
    issues = [f"# 失败与限制\n\n本轮完成 {len(rows)} 个任务策略单元，任务未通过 {len(failed)} 个。"]
    issues.extend(f"- {k} 共 {v} 个。" for k, v in reason.items())
    issues.append(
        f"错误采用 {wrong} 个任务。"
        f"v2 在 {missed} 个成功任务中没有观察到引用路径的实际采用。"
        "没有独立召回标签，无法据此确定漏召回。此任务集没有无答案查询标签。"
    )
    if service:
        issues.append(
            "首轮开发夹具缺少生产契约的单独 Ready 行；四臂均在开发阶段阻塞。"
            "修正夹具日志后分别重新核对 HTTP 与清理回执。首轮没有执行持出。"
        )
    else:
        issues.append(
            "首轮冒烟暴露公开 preimage 缺项及通用验证器导入问题。"
            "原始诊断保存在 task-pair-smoke-1，第二次冒烟独立保留。"
            "受控模型无供应商 token 和缓存计量。"
        )
    (path / "failures.md").write_text("\n\n".join(issues) + "\n")
    (path / "report.md").write_text(
        f"# {name}\n\n固定候选为 `{runtime}`。"
        f"计划 {len(cases)} 个任务。"
        f"每题四种策略，各执行一次。本轮实际完成 {len(rows)} 个任务策略单元，"
        f"通过 {len(rows) - len(failed)} 个。\n\n"
        "逐次结果见 raw.jsonl，原有 tasks.jsonl 的字节与哈希保留。"
        "逐条件配对、描述性区间、受控调用、工具预算和延迟见 metrics.json。"
        "真实生成模型调用与真实业务质量均未运行。\n\n"
        f"原始 manifest 另存 manifest-at-execution.json，SHA-256 为 `{sha(initial)}`。\n\n"
        + (
            "原运行的完整 shell 命令没有归档。冻结数据和受控入口见 manifest.json。\n"
            if smoke
            else "从实验分支 v3/ 复验，须另选全新的输出目录名。\n\n```sh\n" + command + "\n```\n"
        )
    )
    if not (path / "independent_review.md").exists() and name != "task-pair-ef42813-02":
        audit = path / "independent-audit.json"
        (path / "independent_review.md").write_text(
            "# 独立审阅\n\n"
            + (
                "本轮已有独立对账文件 independent-audit.json。"
                "它记录源码、任务分母、策略分组、去重收据、费用与用量。哈希为 `"
                + sha(audit)
                + "`。独立对账不验证真实模型质量。\n"
                if audit.exists()
                else "此开发诊断没有另行独立审阅，状态为 NOT_RUN。"
                "开发诊断和生产回执见 failures.md 与原始文件。\n"
            )
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    package(parser.parse_args().directory)
