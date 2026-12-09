"""Explicit, real local ONNX cross-encoder gate."""

import math
from concurrent.futures import ThreadPoolExecutor

import pytest

from mgar_v3.domain import DomainError
from mgar_v3.rag.bge import BGEClient
from mgar_v3.rag.cross_encoder import CrossEncoderReranker, prepare


def test_joint_scores_reorder_pairs_and_report_real_revision(settings):
    model = CrossEncoderReranker(settings)
    assert model.signature != BGEClient(settings).signature and len(model.revision) == 40
    queries = ["Which city contains the Eiffel Tower?", "Which procedure protects penguin eggs?"]
    passages = ["Paris is home to the Eiffel Tower.", "Adult penguins keep their eggs warm."]
    with ThreadPoolExecutor(2) as pool:
        scores = list(pool.map(lambda q: model.rerank(q, passages), queries))
    assert scores[0][0] > scores[0][1] and scores[1][0] < scores[1][1]
    assert all(math.isfinite(x) for r in scores for x in r)
    assert model.rerank(queries[0], passages[::-1]) == pytest.approx(scores[0][::-1], abs=1e-5)
    assert model.rerank(queries[0], []) == []


def test_reranker_reports_unavailable_or_corrupted_assets(settings, tmp_path):
    missing = CrossEncoderReranker(
        settings.model_copy(update={"memory_reranker_path": tmp_path / "absent"})
    )
    with pytest.raises(DomainError) as err:
        missing.rerank("query", ["one"])
    assert err.value.code == "RERANKER_NOT_INSTALLED"
    (tmp_path / "ranker.onnx").write_bytes(b"bad")
    with pytest.raises(DomainError) as err:
        prepare(tmp_path)
    assert err.value.code == "RERANKER_CHECKSUM_MISMATCH"
    bad = CrossEncoderReranker(settings.model_copy(update={"memory_reranker_path": tmp_path}))
    with pytest.raises(DomainError) as err:
        bad.rerank("query", ["one"])
    assert err.value.code == "RERANKER_CHECKSUM_MISMATCH"
