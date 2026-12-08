"""Bind the imported experiment runtime to the requested Git tree."""

import hashlib
import os
import re
import subprocess
from pathlib import Path

PREFIX = "v3/src/mgar_v3/"


def verify_runtime(runtime: Path) -> dict:
    repository = Path(__file__).resolve().parent
    sha = os.environ.get("MI2_PAIRED_RUNTIME_SHA")
    if sha is None:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repository, text=True
        ).strip()
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("A full runtime commit is required")
    if subprocess.check_output(["git", "cat-file", "-t", sha], cwd=repository).strip() != b"commit":
        raise ValueError("The frozen runtime object must be a Git commit")
    listing = subprocess.check_output(
        ["git", "ls-tree", "--full-tree", "-rz", sha, "--", PREFIX],
        cwd=repository,
    )
    expected = {}
    for entry in listing.split(b"\0"):
        if entry:
            metadata, path = entry.split(b"\t", 1)
            expected[path.decode().removeprefix(PREFIX)] = metadata.split()[2].decode()
    files = {
        path.relative_to(runtime).as_posix(): path
        for path in runtime.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    if not expected or expected.keys() != files.keys():
        raise ValueError("Imported runtime paths differ from the frozen commit")
    measured = hashlib.sha256()
    for name in sorted(files):
        data = files[name].read_bytes()
        blob = b"blob " + str(len(data)).encode() + b"\0" + data
        if hashlib.sha1(blob).hexdigest() != expected[name]:
            raise ValueError(f"Imported runtime differs from the frozen commit at {name}")
        measured.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    return {"source_sha": sha, "runtime_sha256": measured.hexdigest(), "runtime_files": len(files)}
