"""Observe the pinned score.py driver, real model calls and local CPU use with CPython 3.12."""

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import CodeType


def host_sample():
    parts = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    memory = {
        line.split(":")[0]: int(line.split()[1])
        for line in Path("/proc/meminfo").read_text().splitlines()
        if line.startswith(("MemAvailable:", "MemTotal:"))
    }
    tasks = [os.getpid()]
    visited = set()
    ticks = rss = 0
    while tasks:
        pid = tasks.pop()
        if pid in visited:
            continue
        visited.add(pid)
        root = Path(f"/proc/{pid}")
        try:
            stat = (root / "stat").read_text().rsplit(")", 1)[1].split()
            ticks += int(stat[11]) + int(stat[12])
            rss += int(stat[21]) * os.sysconf("SC_PAGE_SIZE")
            for child in (root / "task").glob("*/children"):
                tasks.extend(map(int, child.read_text().split()))
        except OSError:
            continue
    return dict(
        monotonic=time.monotonic(),
        host_ticks=sum(parts),
        host_idle=parts[3] + parts[4],
        host_used_kib=memory["MemTotal"] - memory["MemAvailable"],
        available_kib=memory["MemAvailable"],
        runner_tree_cpu_ticks=ticks,
        runner_tree_rss_bytes=rss,
    )


def run(directory, results, profile):
    # Obtain all effective runtime modules, including score.py, from the frozen release checkout.
    sys.path.insert(0, str(Path.cwd() / "eval/memory-experiment"))
    from build import dump, read, sha
    from score import ARMS, BGEClient, CrossEncoderReranker, percentile
    from score import run as measure

    profile.mkdir(mode=0o700, parents=True, exist_ok=False)
    capacity = read(directory / "manifest.json").get("capacity_only", False)
    code = next(
        v for v in measure.__code__.co_consts if isinstance(v, CodeType) and v.co_name == "request"
    )
    model_codes = {
        BGEClient.encode_queries.__code__: "bge_query",
        CrossEncoderReranker.rerank.__code__: "rerank",
    }
    cells = {}
    local = threading.local()
    lock = threading.Lock()
    stop = threading.Event()
    trace = (profile / "model-times.jsonl").open("x", buffering=1)
    monitor = sys.monitoring
    tool = monitor.OPTIMIZER_ID
    monitor.use_tool_id(tool, "mi2_measured_real_models")
    state = {"cell": None}

    def start(code_object, offset):
        if code_object is code:
            args = sys._getframe(1).f_locals
            key = (args["arm"], args["concurrency"])
            local.key = key if args["iteration"] >= 0 else None
            local.counts = {}
            local.times = {}
            local.starts = {}
            local.case = args["q"]["id"]
            local.i = args["iteration"]
            if local.key:
                with lock:
                    if key not in cells:
                        sample = host_sample()
                        cells[key] = {"samples": [sample], "rows": [], "first": sample}
                    state["cell"] = key
        elif getattr(local, "key", None):
            local.starts[code_object] = time.monotonic()

    def end(code_object, offset, value):
        if code_object is not code and code_object not in model_codes:
            return
        key = getattr(local, "key", None)
        if not key:
            return
        if code_object is code:
            row = dict(
                case=local.case,
                arm=key[0],
                concurrency=key[1],
                index=local.i,
                calls=local.counts,
                seconds=local.times,
            )
            with lock:
                series = cells[key]
                series["rows"].append(row)
                print(json.dumps(row), file=trace)
                if len(series["rows"]) == (key[1] if capacity else max(10, key[1])):
                    last = host_sample()
                    series["samples"].append(last)
                    series["last"] = last
                    state["cell"] = None
            local.key = None
        elif code_object in local.starts:
            name = model_codes[code_object]
            local.times[name] = (
                local.times.get(name, 0) + time.monotonic() - local.starts.pop(code_object)
            )
            local.counts[name] = local.counts.get(name, 0) + 1

    def sample():
        with (profile / "host.jsonl").open("x", buffering=1) as output:
            while not stop.wait(0.5):
                with lock:
                    key = state["cell"]
                if key:
                    observation = host_sample()
                    print(json.dumps(dict(cell=key, **observation)), file=output)
                    with lock:
                        if state["cell"] == key:
                            cells[key]["samples"].append(observation)

    for event, handler in (
        (monitor.events.PY_START, start),
        (monitor.events.PY_RETURN, end),
        (monitor.events.PY_UNWIND, end),
    ):
        monitor.register_callback(tool, event, handler)
    # Unwind is a global event in the CPython 3.12 monitoring API.
    monitor.set_events(tool, monitor.events.PY_UNWIND)
    for target in (code, *model_codes):
        monitor.set_local_events(
            tool,
            target,
            monitor.events.PY_START | monitor.events.PY_RETURN,
        )
    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    try:
        measure(directory, results, "performance", "dev", ARMS, [1, 5, 10, 50], 30000)
    finally:
        stop.set()
        sampler.join()
        monitor.free_tool_id(tool)
        trace.close()
        measurements = {}
        for (arm, concurrency), group in cells.items():
            first, last = group["first"], group.get("last")
            if not last:
                continue
            delta = last["host_ticks"] - first["host_ticks"]
            seconds = last["monotonic"] - first["monotonic"]
            rows = group["rows"]
            samples = group["samples"]
            costs = {}
            for name in model_codes.values():
                times = [r["seconds"][name] for r in rows if name in r["seconds"]]
                costs[name] = {
                    "actual_calls": sum(r["calls"].get(name, 0) for r in rows),
                    "requests_with_calls": len(times),
                    "ms_per_request": {
                        f"p{p}": 1000 * percentile(times, p / 100) if times else None
                        for p in (50, 95, 99)
                    },
                }
            measurements[f"{arm}:{concurrency}"] = dict(
                samples=len(samples),
                seconds=seconds,
                requests=len(rows),
                host_busy_pct=(
                    100 * (1 - (last["host_idle"] - first["host_idle"]) / delta) if delta else None
                ),
                runner_tree_cpu_core_equivalents=(
                    (last["runner_tree_cpu_ticks"] - first["runner_tree_cpu_ticks"])
                    / os.sysconf("SC_CLK_TCK")
                    / seconds
                ),
                runner_tree_peak_rss_bytes=max(s["runner_tree_rss_bytes"] for s in samples),
                host_peak_used_kib=max(s["host_used_kib"] for s in samples),
                models=costs,
            )
        dump(
            profile / "resources.json",
            dict(
                observer_sha256=sha(Path(__file__).read_bytes()),
                gpu="N/A, locked CPUExecutionProvider",
                host_metric="Shared WSL2 host; per-process tree RSS can double-count shared pages.",
                units=measurements,
            ),
        )


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("directory", type=Path)
    a.add_argument("results", type=Path)
    a.add_argument("profile", type=Path)
    ns = a.parse_args()
    run(ns.directory.resolve(), ns.results.resolve(), ns.profile.resolve())
