"""Offline joint query/passage classifier. No generative model or network dependency."""

import hashlib
import importlib
import json
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

LIMIT = 1024 * 1024


class Reranker:
    def __init__(self, model: Path, lock: dict[str, Any]):
        if sys.version_info[:2] != (3, 12) or any(
            version(k) != v for k, v in lock["versions"].items()
        ):
            raise ValueError("RERANKER_RUNTIME_MISMATCH")
        for name, expected in lock["files"].items():
            with (model / name).open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != expected:
                    raise ValueError("RERANKER_CHECKSUM_MISMATCH")
        ort = importlib.import_module("onnxruntime")
        self.np = importlib.import_module("numpy")
        self.tokenizer = importlib.import_module("tokenizers").Tokenizer.from_file(
            str(model / "tokenizer.json")
        )
        self.tokenizer.enable_truncation(
            max_length=lock["max_pair_tokens"], strategy=lock["truncation"]
        )
        self.tokenizer.no_padding()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = lock["intra_op_threads"]
        opts.inter_op_num_threads = lock["inter_op_threads"]
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(
            str(model / "ranker.onnx"), opts, providers=[lock["device"]]
        )
        self.lock = lock

    def scores(self, query: str, documents: list[str]) -> list[float]:
        if not isinstance(query, str) or not query.strip() or not 1 <= len(documents) <= 256:
            raise ValueError("RERANKER_INPUT_INVALID")
        if any(not isinstance(d, str) or not d.strip() for d in documents):
            raise ValueError("RERANKER_INPUT_INVALID")
        values: list[float] = []
        for i in range(0, len(documents), self.lock["batch_size"]):
            encoded = self.tokenizer.encode_batch(
                [(query, d) for d in documents[i : i + self.lock["batch_size"]]],
                add_special_tokens=True,
            )
            n = max(len(row.ids) for row in encoded)
            input_ids = self.np.array(
                [row.ids + [self.lock["pad_id"]] * (n - len(row.ids)) for row in encoded],
                dtype=self.np.int64,
            )
            mask = self.np.array(
                [[1] * len(row.ids) + [0] * (n - len(row.ids)) for row in encoded],
                dtype=self.np.int64,
            )
            logits = self.session.run(["logits"], {"input_ids": input_ids, "attention_mask": mask})[
                0
            ]
            if logits.shape != (len(encoded), 1) or not self.np.isfinite(logits).all():
                raise ValueError("RERANKER_INVALID_SCORES")
            values.extend(float(v) for v in logits[:, 0])
        return values


def serve(directory: Path, lockfile: Path) -> None:
    raw = lockfile.read_bytes()
    signature = hashlib.sha256(raw).hexdigest()
    model = None
    for line in sys.stdin.buffer:
        try:
            if len(line) > LIMIT:
                raise ValueError("RERANKER_INPUT_LIMIT")
            request = json.loads(line)
            if request["signature"] != signature:
                raise ValueError("RERANKER_SIGNATURE_MISMATCH")
            if model is None:
                model = Reranker(directory, json.loads(raw))
            result = {
                "signature": signature,
                "scores": model.scores(request["query"], request["documents"]),
            }
        except (FileNotFoundError, ImportError):
            result = {"error": "RERANKER_NOT_INSTALLED"}
        except ValueError as exc:
            result = {
                "error": str(exc) if str(exc).startswith("RERANKER_") else "RERANKER_INVALID_INPUT"
            }
        except Exception:
            result = {"error": "RERANKER_INFERENCE_FAILED"}
        print(json.dumps(result, allow_nan=False), flush=True)


if __name__ == "__main__":
    serve(Path(sys.argv[1]), Path(sys.argv[2]))
