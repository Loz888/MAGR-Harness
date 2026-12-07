import hashlib
import math
from typing import Protocol

from mgar_v3.domain import DomainError
from mgar_v3.rag.text import terms


class Embedder(Protocol):
    dimension: int
    model_id: str
    mode: str

    def embed(self, texts: list[str]) -> list[list[float]]: ...


def normalize(values: list[float], dimension: int) -> list[float]:
    if len(values) != dimension or any(not math.isfinite(v) for v in values):
        raise DomainError("EMBEDDING_DIMENSION", "Embedding dimensions or values are invalid")
    norm = math.sqrt(sum(v * v for v in values))
    if norm < 1e-12:
        raise DomainError("EMBEDDING_EMPTY", "No usable word vectors in the source")
    return [v / norm for v in values]


class FixtureEmbedding:
    dimension = 300
    model_id = "fixture-token-hash-v1:300"
    mode = "fixture"

    def embed(self, texts: list[str]) -> list[list[float]]:
        results = []
        for text in texts:
            values = [0.0] * self.dimension
            for token in terms(text):
                h = hashlib.sha256(token.encode()).digest()
                values[int.from_bytes(h[:4], "big") % self.dimension] += 1.0 if h[4] % 2 else -1.0
            results.append(normalize(values, self.dimension))
        return results
