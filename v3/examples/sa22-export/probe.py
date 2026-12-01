"""Verifier-owned check for the missing final CSV row."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path


def observe():
    try:
        child = subprocess.run(
            [sys.executable, "-I", "-B", "export_rows.py"],
            input=b'[["alpha"], ["omega"]]',
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "error"
    if child.returncode != 0 or child.stderr:
        return "error"
    if child.stdout == b"name\nalpha\n":
        return "assertion_failed"
    if child.stdout == b"name\nalpha\nomega\n":
        return "passed"
    return "error"


if __name__ == "__main__":
    outcome = observe()
    frame = {
        "plan_id": "export-last-row",
        "asset_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "cases": [{"id": "last-row", "status": outcome}],
    }
    print("HARNESS_PUBLIC_PROBE_V1 " + json.dumps(frame))
    sys.exit(0 if outcome == "passed" else 1)
