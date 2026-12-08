"""Pinned local multilingual cross-encoder running in the isolated ONNX interpreter."""

from __future__ import annotations

import argparse
import atexit
import functools
import hashlib
import json
import math
import os
import selectors
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from mgar_v3.domain import DomainError
from mgar_v3.settings import ROOT, Settings

LOCK = ROOT / "config/bge-runtime/reranker-lock.json"
PIN = json.loads(LOCK.read_bytes())


class _Process:
    def __init__(self, python: Path, directory: Path):
        self.pid = os.getpid()
        self.python = python
        self.directory = directory
        self.process: subprocess.Popen[bytes] | None = None
        self.mutex = threading.Lock()
        atexit.register(self.close)

    def close(self) -> None:
        if self.process and self.pid == os.getpid():
            self.process.kill()
            self.process.communicate()
            self.process = None

    def request(self, data: bytes) -> dict[str, Any]:
        if not self.mutex.acquire(timeout=120):
            raise DomainError("RERANKER_QUEUE_FULL", "Local reranker is busy", 503)
        try:
            if self.process is None or self.process.poll() is not None:
                self.close()
                if not self.python.is_file() or not self.directory.is_dir():
                    raise DomainError("RERANKER_NOT_INSTALLED", "Prepare the pinned reranker", 503)
                self.process = subprocess.Popen(
                    [
                        self.python,
                        "-I",
                        Path(__file__).with_name("cross_encoder_worker.py"),
                        self.directory,
                        LOCK,
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env={"PATH": os.defpath, "LANG": "C.UTF-8", "TOKENIZERS_PARALLELISM": "false"},
                )
            assert self.process.stdin and self.process.stdout
            self.process.stdin.write(data)
            self.process.stdin.flush()
            with selectors.DefaultSelector() as ready:
                ready.register(self.process.stdout, selectors.EVENT_READ)
                if not ready.select(120):
                    raise TimeoutError
            response = json.loads(self.process.stdout.readline(65536))
            if not isinstance(response, dict):
                raise ValueError("Invalid reranker reply")
            return response
        except (OSError, ValueError) as exc:
            self.close()
            raise DomainError(
                "RERANKER_UNAVAILABLE", "Local ranking process is unavailable", 503
            ) from exc
        finally:
            self.mutex.release()


@functools.lru_cache(maxsize=4)
def _process(python: Path, model: Path, pid: int) -> _Process:
    # A fork must not reuse its parent's request/response pipes.
    return _Process(python, model)


class CrossEncoderReranker:
    model_id: str = PIN["model_id"]
    revision: str = PIN["revision"]
    signature = hashlib.sha256(LOCK.read_bytes()).hexdigest()
    is_cross_encoder = True

    def __init__(self, settings: Settings):
        self.python = settings.bge_python.absolute()
        self.model = settings.memory_reranker_path.resolve()

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        if not documents:
            return []
        data = (
            json.dumps(
                dict(query=query, documents=documents, signature=self.signature), ensure_ascii=False
            ).encode()
            + b"\n"
        )
        if len(data) > 1024 * 1024 or len(documents) > 256:
            raise DomainError(
                "RERANKER_INPUT_LIMIT", "Reranker candidate batch exceeds budget", 413
            )
        result = _process(self.python, self.model, os.getpid()).request(data)
        if code := result.get("error"):
            raise DomainError(code, "Reranker could not score candidates", 503)
        values = result.get("scores")
        if (
            result.get("signature") != self.signature
            or not isinstance(values, list)
            or len(values) != len(documents)
            or not all(type(x) in {int, float} and math.isfinite(x) for x in values)
        ):
            raise DomainError(
                "RERANKER_INVALID_RESULT", "Reranker did not return finite scores", 503
            )
        return values


def prepare(directory: Path) -> None:
    """Explicit offline deployment step; requests never download a model."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, expected in PIN["files"].items():
        path = directory / name
        if path.exists():
            with path.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                    raise DomainError(
                        "RERANKER_CHECKSUM_MISMATCH", "Existing artifact hash differs"
                    )
            continue
        url = (
            f"https://huggingface.co/{PIN['model_id']}/resolve/{PIN['revision']}/"
            + PIN["remote_files"][name]
        )
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temporary:
            staged = Path(temporary.name)
            try:
                with urlopen(url, timeout=180) as response:
                    shutil.copyfileobj(response, temporary, 1024 * 1024)
                temporary.flush()
                with staged.open("rb") as file:
                    if hashlib.file_digest(file, "sha256").hexdigest() != expected:
                        raise DomainError("RERANKER_CHECKSUM_MISMATCH", "Download hash differs")
                os.replace(staged, path)
            finally:
                staged.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prepare and verify the pinned local reranker")
    parser.add_argument("command", choices=["prepare"])
    parser.parse_args()
    prepare(Settings().memory_reranker_path)
    print(
        json.dumps(
            dict(
                model=CrossEncoderReranker.model_id,
                revision=CrossEncoderReranker.revision,
                signature=CrossEncoderReranker.signature,
            )
        )
    )
