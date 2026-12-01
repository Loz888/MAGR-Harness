"""Controller-owned probe for one frozen Python function call and expected return value."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, BinaryIO


def json_value(value: Any) -> bool:
    if type(value) in (str, int, float, bool, type(None)):
        return True
    if type(value) is list:
        return all(json_value(item) for item in value)
    return type(value) is dict and all(
        type(key) is str and json_value(item) for key, item in value.items()
    )


def observe(spec: dict[str, Any], channel: BinaryIO) -> None:
    # The project may print, raise AssertionError or exit. Only a returned JSON value
    # reaches the comparison in the separate controller process.
    with open(os.devnull, "wb") as quiet:
        os.dup2(quiet.fileno(), 1)
        os.dup2(quiet.fileno(), 2)
    try:
        root = Path.cwd().joinpath(spec["import_root"]).resolve(strict=True)
        sys.path.insert(0, str(root))
        module = importlib.import_module(spec["module"])
        if not module.__file__ or Path(module.__file__).resolve() != root / spec["module_file"]:
            raise ImportError("Frozen project module did not resolve inside the project")
        value = getattr(module, spec["function"])(*spec["args"], **spec["kwargs"])
        if not json_value(value):
            raise TypeError("The function did not return a JSON-compatible value")
        payload = json.dumps({"value": value}, allow_nan=False).encode()
        if len(payload) > 65536:
            raise ValueError("Return value exceeds 64 KiB")
    except BaseException as exc:
        payload = json.dumps({"error": type(exc).__name__}).encode()
    channel.write(payload)
    channel.flush()


def main(spec: dict[str, Any], plan_id: str, case_id: str) -> None:
    if sys.argv[1:] == ["--observe"]:
        with os.fdopen(os.dup(1), "wb") as channel:
            observe(spec, channel)
        return
    status, detail = "error", "The target did not produce a complete observation"
    try:
        with tempfile.TemporaryFile() as channel:
            child = subprocess.run(
                [sys.executable, "-I", "-B", __file__, "--observe"],
                stdout=channel, stderr=subprocess.DEVNULL, check=False,
            )
            channel.seek(0)
            data = channel.read(65537)
        if child.returncode == 0 and 0 < len(data) <= 65536:
            observation = json.loads(data)
            if set(observation) == {"value"}:
                actual = observation["value"]
                status = "passed" if actual == spec["expected"] else "assertion_failed"
                detail = "Observed " + json.dumps(actual, ensure_ascii=True)[:380]
                detail += ", expected " + json.dumps(spec["expected"], ensure_ascii=True)[:380]
            elif set(observation) == {"error"}:
                detail = "Could not observe a return value: " + str(observation["error"])[:100]
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        detail = type(exc).__name__
    frame = {
        "plan_id": plan_id, "asset_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "cases": [{"id": case_id, "status": status, "detail": detail}],
    }
    print("HARNESS_PUBLIC_PROBE_V1 " + json.dumps(frame))
    sys.exit({"passed": 0, "assertion_failed": 1, "error": 2}[status])
