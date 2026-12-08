"""Build a reproducible source release for a frozen Harness source revision."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import subprocess
import tarfile
import tempfile
import tomllib
from fnmatch import fnmatchcase
from io import BytesIO
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "magr-harness"
RELEASE_PATHS = (
    "AGENTS.md", "Makefile", "README.md", "pyproject.toml", "uv.lock",
    "config", "deploy", "docs", "eval", "examples", "fixtures", "migrations",
    "scripts", "src", "tests", "web",
)
PUBLIC_GA12_PATHS = (
    "experiments/general-agent/ga12/dev.jsonl",
    "experiments/general-agent/ga12/dev.freeze.json",
    "experiments/general-agent/ga12/holdout.commitment.json",
    "experiments/general-agent/ga12/holdout.first.receipt.json",
    "experiments/general-agent/ga12/holdout.recheck.receipt.json",
)
RUNTIME_SCRIPTS = (
    "bootstrap", "build_h12_sandbox", "build_r03_sandbox", "build_r5_sandbox",
    "install_github_mcp", "install_rag_models", "r4", "r4_local", "setup_watchdog",
)


def build_release(
    revision: str, output: Path, *, profile: Literal["full", "runtime"] = "full",
) -> dict[str, str]:
    def git(*args: str) -> bytes:
        return subprocess.check_output(("git", "-C", str(ROOT.parent), *args))

    verified = git("rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
    commit = verified.decode().strip()
    epoch = int(git("show", "-s", "--format=%ct", commit))
    tree = f"{commit}:v3"
    # Older tagged revisions predate the benchmark's public assets.
    listing = git("ls-tree", "-r", "--name-only", "-z", tree, "--", *PUBLIC_GA12_PATHS)
    tracked = set(listing.decode().split("\0"))
    paths = (*RELEASE_PATHS, *(path for path in PUBLIC_GA12_PATHS if path in tracked))
    wheel_excludes: list[str] = []
    if profile == "runtime":
        config = tomllib.loads(git("show", f"{commit}:v3/pyproject.toml").decode())
        wheel_excludes = config["tool"]["hatch"]["build"]["targets"]["wheel"].get("exclude", [])
        if not wheel_excludes:
            raise ValueError("This revision predates runtime packaging. Use --profile full.")
        paths = (
            *(p for p in RELEASE_PATHS if p not in {"tests", "eval", "scripts"}),
            *(f"scripts/{name}.py" for name in RUNTIME_SCRIPTS),
        )
    memory_docs = "docs/memory-intelligence-v2/"
    listed = git("ls-tree", "-r", "--name-only", "-z", commit, "--", memory_docs)
    current_docs = []
    for name in listed.decode().split("\0"):
        if not name:
            continue
        relative = Path(name.removeprefix(memory_docs))
        if len(relative.parts) == 1 and relative.suffix == ".md":
            current_docs.append(name)
        elif len(relative.parts) == 2 and relative.parts[0] == "evidence":
            if relative.suffix == ".json" or (profile == "full" and relative.suffix == ".py"):
                current_docs.append(name)
    has_current_contract = memory_docs + "IMPLEMENTATION_TASKBOOK.md" in current_docs
    raw = git("archive", "--format=tar", f"--prefix={PREFIX}/", tree, *paths)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as file:
        scratch = Path(file.name)
        try:
            items = {}
            with (tarfile.open(fileobj=BytesIO(raw), mode="r:") as source,
                  gzip.GzipFile(filename="", mode="wb", fileobj=file, mtime=0) as compressed,
                  tarfile.open(mode="w|", fileobj=compressed) as bundle):
                for entry in source:
                    name = entry.name.removeprefix(PREFIX + "/")
                    if has_current_contract and name.startswith(memory_docs):
                        continue
                    if profile == "runtime":
                        # Omitting empty directories also prevents implicit namespace imports.
                        if entry.isdir():
                            continue
                        rule = next((p for p in reversed(wheel_excludes)
                                     if fnmatchcase("/" + name, p.lstrip("!"))), None)
                        if rule and not rule.startswith("!"):
                            continue
                    entry.mtime = epoch
                    entry.pax_headers.pop("mtime", None)
                    if entry.issym() or (not entry.isfile() and not entry.isdir()):
                        raise ValueError(f"Unsupported release entry: {entry.name}")
                    if entry.isfile():
                        blob = source.extractfile(entry)
                        assert blob is not None
                        data = blob.read()
                        items[name] = hashlib.sha256(data).hexdigest()
                        bundle.addfile(entry, BytesIO(data))
                    else:
                        bundle.addfile(entry)
                for name in current_docs if has_current_contract else ():
                    data = git("show", f"{commit}:{name}")
                    entry = tarfile.TarInfo(f"{PREFIX}/{name}")
                    entry.mtime = epoch
                    entry.size = len(data)
                    bundle.addfile(entry, BytesIO(data))
                    items[name] = hashlib.sha256(data).hexdigest()
                manifest = json.dumps({
                    "schema": "magr-harness-release-v1", "commit": commit, "files": items,
                    **({"profile": "runtime"} if profile == "runtime" else {}),
                }, sort_keys=True, indent=2).encode() + b"\n"
                info = tarfile.TarInfo(PREFIX + "/RELEASE.json")
                info.mtime, info.size, info.mode = epoch, len(manifest), 0o644
                bundle.addfile(info, BytesIO(manifest))
            file.flush()
            os.fsync(file.fileno())
            os.link(scratch, output)
        finally:
            scratch.unlink()
    with output.open("rb") as archive:
        checksum = hashlib.file_digest(archive, "sha256").hexdigest()
    return {"commit": commit, "archive": str(output), "sha256": checksum}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", default="HEAD")
    parser.add_argument("--profile", choices=("full", "runtime"), default="full")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = build_release(args.revision, args.output, profile=args.profile)
    print(json.dumps(result, sort_keys=True))
