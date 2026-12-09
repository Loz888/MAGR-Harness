"""Explicit deterministic 1024-D encoder for PG engineering tests only."""

import hashlib
import math
from types import SimpleNamespace

from mgar_v3.domain import DomainError
from mgar_v3.memory.hybrid import IndexService


class Encoder:
    signature = "explicit-1024-test-fixture"

    def __init__(self):
        self.document_count = 0
        self.query_count = 0
        self.query_texts = []

    def _encode(self, texts):
        vectors = []
        for text in texts:
            v = [0.0] * 1024
            for token in text.lower().split():
                v[hashlib.sha256(token.encode()).digest()[0]] += 1
            if not any(v):
                v[0] = 1
            norm = math.hypot(*v)
            vectors.append([n / norm for n in v])
        return SimpleNamespace(
            signature=self.signature,
            vectors=vectors,
            token_counts=[len(t.split()) + 2 for t in texts],
            truncated=False,
        )

    def encode_queries(self, texts):
        self.query_count += len(texts)
        self.query_texts.extend(texts)
        return self._encode(texts)

    def encode_documents(self, texts):
        self.document_count += len(texts)
        return self._encode(texts)


class OfflineQueryEncoder(Encoder):
    def encode_queries(self, texts):
        raise DomainError("BGE_UNAVAILABLE", "offline query worker fixture", 503)


def drain_personal(engine, monkeypatch, encoder=None):
    encoder = encoder or Encoder()
    monkeypatch.setattr("mgar_v3.rag.bge.BGEClient", lambda settings: encoder)
    index = IndexService(engine.settings, engine=engine)
    while index.run_once():
        pass
    return encoder
