"""Shared private BGE service, explicit model preparation and typed encoding results."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from mgar_v3.domain import DomainError
from mgar_v3.settings import ROOT, Settings

LOCK = ROOT / "config/bge-runtime/model-lock.json"
MAX_REQUEST = 256 * 1024


def prepare_model(directory: Path, output: Path) -> dict[str, Any]:
    lock = json.loads(LOCK.read_bytes())
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, expected in lock["files"].items():
        path = directory / name
        if path.exists():
            with path.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                    raise DomainError("BGE_FILE_CORRUPT", f"Model checksum failed for {name}")
            continue
        url = f"https://huggingface.co/{lock['model_id']}/resolve/{lock['revision']}/onnx/{name}"
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as scratch:
            temporary = Path(scratch.name)
            try:
                with urlopen(url, timeout=120) as source:
                    shutil.copyfileobj(source, scratch, 1024 * 1024)
                scratch.flush()
                with temporary.open("rb") as source_file:
                    if hashlib.file_digest(source_file, "sha256").hexdigest() != expected:
                        raise DomainError("BGE_FILE_CORRUPT", f"Downloaded checksum failed: {name}")
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    report = {**lock, "signature": hashlib.sha256(LOCK.read_bytes()).hexdigest()}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return report


@dataclass(frozen=True)
class EmbeddingBatch:
    vectors: list[list[float]]
    token_counts: list[int]
    signature: str
    dimension: int = 1024
    truncated: bool = False


class BGEClient:
    dimension = 1024
    mode = "bge_m3"
    model_id = "BAAI/bge-m3"

    def __init__(self, settings: Settings):
        self.model = settings.bge_model_path.resolve()
        self.python = settings.bge_python.absolute()
        self.signature = hashlib.sha256(LOCK.read_bytes()).hexdigest()
        key = hashlib.sha256(
            json.dumps([str(self.model), str(self.python), self.signature]).encode()
        ).hexdigest()[:24]
        directory = Path(tempfile.gettempdir()) / f"mgar-bge-{os.getuid()}-{key}"
        # Linux sockaddr_un reserves one byte of its 108-byte path for NUL.
        # Preserve the original TMPDIR isolation when shortening the socket path.
        if len(os.fsencode(directory / "worker.sock")) >= 108:
            short_key = hashlib.sha256(os.fsencode(directory)).hexdigest()[:24]
            directory = Path("/tmp") / f"mgar-bge-{os.getuid()}-{short_key}"
        self.directory = directory

    def _socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.settimeout(120)
            deadline = time.monotonic() + 5
            while True:
                try:
                    sock.connect(str(self.directory / "worker.sock"))
                    return sock
                except BlockingIOError as exc:
                    # A Unix listen backlog reports EAGAIN instead of waiting for a slot.
                    # No request has been sent. Bound time waiting for queue admission.
                    if time.monotonic() >= deadline:
                        raise DomainError(
                            "BGE_QUEUE_FULL", "BGE worker queue is full", 503
                        ) from exc
                    time.sleep(0.025)
        except Exception:
            sock.close()
            raise

    def _connect(self) -> socket.socket:
        self.directory.mkdir(mode=0o700, exist_ok=True)
        permissions = self.directory.lstat()
        if (
            not stat.S_ISDIR(permissions.st_mode)
            or permissions.st_uid != os.getuid()
            or stat.S_IMODE(permissions.st_mode) != 0o700
        ):
            raise DomainError("BGE_SOCKET_PERMISSIONS", "BGE socket directory must be private", 503)
        try:
            return self._socket()
        except (ConnectionRefusedError, FileNotFoundError):
            pass
        # Serialize process starts from API workers, indexing jobs and diagnostic commands.
        with (self.directory / "start.lock").open("a+b") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            try:
                return self._socket()
            except (ConnectionRefusedError, FileNotFoundError):
                (self.directory / "worker.sock").unlink(missing_ok=True)
            if not self.python.is_file() or not self.model.is_dir():
                raise DomainError(
                    "BGE_NOT_INSTALLED", "Prepare the model and frozen BGE runtime", 503
                )
            proc = subprocess.Popen(
                [
                    str(self.python),
                    "-I",
                    str(Path(__file__).with_name("bge_worker.py")),
                    str(self.directory),
                    str(self.model),
                    str(LOCK),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env={"PATH": os.defpath, "LANG": "C.UTF-8"},
            )
            threading.Thread(target=proc.wait, daemon=True).start()
            for _ in range(100):
                try:
                    return self._socket()
                except (FileNotFoundError, ConnectionRefusedError):
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
        raise DomainError("BGE_UNAVAILABLE", "Frozen BGE worker did not start", 503)

    def _batch(self, kind: str, texts: list[str]) -> EmbeddingBatch:
        if not texts:
            raise DomainError("EMBEDDING_EMPTY", "An embedding batch must contain text", 422)
        vectors: list[list[float]] = []
        counts: list[int] = []
        for start in range(0, len(texts), 4):
            batch = texts[start : start + 4]
            request = (
                json.dumps(
                    {"kind": kind, "texts": batch, "signature": self.signature}, ensure_ascii=False
                ).encode()
                + b"\n"
            )
            if len(request) > MAX_REQUEST:
                raise DomainError("BGE_REQUEST_LIMIT", "BGE batch exceeds its byte limit", 413)
            try:
                with self._connect() as sock, sock.makefile("rb") as reader:
                    sock.sendall(request)
                    response = json.loads(reader.readline(512 * 1024))
            except (OSError, ValueError) as exc:
                raise DomainError("BGE_UNAVAILABLE", "BGE worker is unavailable", 503) from exc
            if code := response.get("error"):
                raise DomainError(
                    code,
                    "BGE request failed",
                    422
                    if code in {"QUERY_TOO_LONG", "PASSAGE_TOO_LONG", "EMBEDDING_EMPTY"}
                    else 503,
                )
            sizes = response.get("token_counts", [])
            if (
                response.get("signature") != self.signature
                or response.get("dimension") != 1024
                or response.get("truncated") is not False
                or len(sizes) != len(batch)
                or any(type(x) is not int or x < 1 for x in sizes)
            ):
                raise DomainError("BGE_RESPONSE_MISMATCH", "BGE response metadata is invalid", 503)
            counts.extend(sizes)
            if kind == "count":
                continue
            values = response.get("vectors", [])
            if len(values) != len(batch) or any(
                len(v) != 1024 or not math.isclose(math.hypot(*v), 1.0, abs_tol=1e-5)
                for v in values
            ):
                raise DomainError("BGE_OUTPUT_INVALID", "BGE response vector is invalid", 503)
            vectors.extend(values)
        return EmbeddingBatch(vectors, counts, self.signature)

    def token_counts(self, texts: list[str]) -> list[int]:
        return self._batch("count", texts).token_counts

    def encode_queries(self, texts: list[str]) -> EmbeddingBatch:
        return self._batch("query", texts)

    def encode_documents(self, texts: list[str]) -> EmbeddingBatch:
        return self._batch("passage", texts)

    def doctor(self) -> dict[str, Any]:
        result = self.encode_queries(["BGE readiness"])
        return {
            "model": self.model_id,
            "signature": self.signature,
            "dimension": result.dimension,
            "ready": True,
            "token_count": result.token_counts[0],
            "truncated": result.truncated,
        }
