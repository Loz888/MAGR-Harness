"""CPU inference subprocess. Its interpreter only needs the frozen BGE runtime."""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import socketserver
import sys
import time
from importlib.metadata import version
from pathlib import Path
from typing import Any

MAX_REQUEST = 256 * 1024


class EncodingError(ValueError):
    pass


class Encoder:
    def __init__(self, model: Path, lock: dict[str, Any]):
        if sys.version_info[:2] != (3, 12) or any(
            version(name) != expected for name, expected in lock["versions"].items()
        ):
            raise EncodingError("BGE_RUNTIME_MISMATCH")
        for name, expected in lock["files"].items():
            with (model / name).open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() != expected:
                    raise EncodingError("BGE_FILE_CORRUPT")
        ort = importlib.import_module("onnxruntime")
        self.np = importlib.import_module("numpy")
        self.tokenizer = importlib.import_module("tokenizers").Tokenizer.from_file(
            str(model / "tokenizer.json")
        )
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        options = ort.SessionOptions()
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
        options.intra_op_num_threads = lock["threads"]
        options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False
        self.session = ort.InferenceSession(
            str(model / "model.onnx"), options, providers=["CPUExecutionProvider"]
        )
        self.lock = lock

    def process(self, kind: str, texts: list[str]) -> dict[str, Any]:
        if kind not in ("query", "passage", "count") or not 1 <= len(texts) <= 4:
            raise EncodingError("BGE_REQUEST_INVALID")
        if any(not isinstance(text, str) or not text.strip() for text in texts):
            raise EncodingError("EMBEDDING_EMPTY")
        encoded = self.tokenizer.encode_batch(texts, add_special_tokens=True)
        counts = [len(item.ids) for item in encoded]
        if kind == "count":
            return {"token_counts": counts}
        if max(counts) > self.lock[f"{kind}_max_tokens"]:
            raise EncodingError("QUERY_TOO_LONG" if kind == "query" else "PASSAGE_TOO_LONG")
        width = max(counts)
        ids = [
            item.ids + [1] * (width - count) for item, count in zip(encoded, counts, strict=True)
        ]
        masks = [[1] * count + [0] * (width - count) for count in counts]
        raw = self.session.run(
            ["sentence_embedding"],
            {
                "input_ids": self.np.array(ids, dtype="int64"),
                "attention_mask": self.np.array(masks, dtype="int64"),
            },
        )[0]
        norms = self.np.linalg.norm(raw, axis=1, keepdims=True)
        if (
            raw.shape != (len(texts), 1024)
            or raw.dtype != self.np.float32
            or not self.np.isfinite(raw).all()
            or not self.np.isfinite(norms).all()
            or (norms < 1e-12).any()
        ):
            raise EncodingError("BGE_OUTPUT_INVALID")
        return {"vectors": (raw / norms).tolist(), "token_counts": counts}


def serve(directory: Path, model: Path, lock_path: Path) -> None:
    lock = json.loads(lock_path.read_bytes())
    signature = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    if (
        hashlib.sha256(lock_path.with_name("uv.lock").read_bytes()).hexdigest()
        != (lock["runtime_lock_sha256"])
    ):
        raise EncodingError("BGE_RUNTIME_MISMATCH")
    encoder = None
    last_request = time.monotonic()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            nonlocal encoder, last_request
            self.connection.settimeout(10)
            try:
                wire = self.rfile.readline(MAX_REQUEST + 1)
                if not wire.endswith(b"\n") or len(wire) > MAX_REQUEST:
                    raise EncodingError("BGE_REQUEST_LIMIT")
                request = json.loads(wire)
                if request["signature"] != signature:
                    raise EncodingError("BGE_SIGNATURE_MISMATCH")
                if encoder is None:
                    encoder = Encoder(model, lock)
                result = encoder.process(request["kind"], request["texts"])
                result.update(signature=signature, dimension=1024, truncated=False)
            except EncodingError as exc:
                result = {"error": str(exc)}
            except (ImportError, FileNotFoundError):
                result = {"error": "BGE_NOT_INSTALLED"}
            except Exception:
                result = {"error": "BGE_INFERENCE_FAILED"}
            with contextlib.suppress(OSError):
                self.wfile.write(json.dumps(result, allow_nan=False).encode() + b"\n")
            last_request = time.monotonic()

    sock = directory / "worker.sock"
    os.umask(0o077)

    class BoundedServer(socketserver.UnixStreamServer):
        request_queue_size = 16

    with BoundedServer(str(sock), Handler) as server:
        server.timeout = 5
        try:
            while time.monotonic() - last_request < 300:
                server.handle_request()
        finally:
            sock.unlink(missing_ok=True)


if __name__ == "__main__":
    serve(*(Path(arg) for arg in sys.argv[1:4]))
