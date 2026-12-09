"""Real PG acceptance for the experiment branch's planner, index writer and four modes."""

import pytest
from mi2_index_fixtures import Encoder
from test_mi2_index import seed

from mgar_v3.domain import DomainError
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.query_planner import plan_query
from mgar_v3.memory.retrieval import MemoryRetriever


class Reranker:
    signature = "fixture:keyword-reordering:v1"
    model_id = "fixture/keyword"
    revision = "fixture-v1"

    def __init__(self):
        self.inputs = []

    def rerank(self, query, documents):
        self.inputs.append(list(documents))
        return [float("SECOND" in text) for text in documents]


def test_four_modes_query_planner_and_scoped_reads(engine):
    cfg = engine.settings.model_copy(update={"memory_allow_unknown_sources": True})
    reranker = Reranker()
    service = IndexService(cfg, Encoder(), engine=engine, reranker=reranker)
    first, second = seed(service, ["match FIRST", "match SECOND"], source_mode=None)
    candidate = service.create()
    while service.step(candidate):
        pass
    service.verify(candidate)
    service.activate(candidate, None)
    for mode in ["bm25", "dense", "hybrid", "hybrid_rerank"]:
        out = service.search_engineering(
            "match", top_k=1, candidate_k=2, mode=mode, include_unknown=True
        )
        assert out["requested_mode"] == out["actual_mode"] == mode
        assert out["query_embedding_count"] == (mode != "bm25")
        assert len(out["hits"]) == 1
        if mode == "hybrid_rerank":
            assert len(reranker.inputs[-1]) == 2 and out["hits"][0]["memory_id"] == second
    strict = service.search_engineering("match", execution_mode="live")
    assert strict["hits"] == [] and strict["requested_mode"] == "bm25"
    procedure = plan_query(cfg, "how to run", top_k=5)
    assert procedure.preferred_kind == "procedural"
    assert procedure.kinds == ["procedural", "episodic"]
    incident = plan_query(cfg, "故障排查", top_k=None)
    assert incident.preferred_kind == "episodic" and incident.kinds == ["episodic", "procedural"]
    assert plan_query(cfg, "继续上一次的任务", top_k=None).kinds == ["episodic"]
    assert plan_query(cfg, "说明架构", top_k=None).kinds == ["semantic"]
    assert plan_query(cfg, "what is version", top_k=5).kinds == ["semantic"]
    assert plan_query(cfg, "故障发生原因", top_k=4, kinds=["semantic"]).kinds == ["semantic"]
    assert plan_query(cfg, "a" * 3000, top_k=8).query_shortened
    retrieval = MemoryRetriever(cfg)
    retrieval.index = service
    result = retrieval.search_memory("match", include_unknown=True)
    assert [h.record.memory_id for h in result.hits] == [h.memory_id for h in result.hits]
    assert result.hits[0].requires_reverification
    assert result.hits[0].source_mode == "unknown"
    with pytest.raises(DomainError) as failure:
        IndexService(cfg).create()
    assert failure.value.code == "MEMORY_ENGINE_REQUIRED"


def test_failed_embeddings_keep_bm25_and_do_not_starve_after_129(engine):
    cfg = engine.settings.model_copy(update={"memory_allow_unknown_sources": True})

    class Broken(Encoder):
        def encode_documents(self, texts):
            if any("FAIL_VECTOR" in t for t in texts):
                raise DomainError("FIXTURE_VECTOR_OFFLINE", "test-only", 503)
            return super().encode_documents(texts)

    service = IndexService(cfg, Broken(), engine=engine)
    gen = service.create()
    service.verify(gen)
    service.activate(gen, None)
    bad = seed(service, ["FAIL_VECTOR " + str(i) for i in range(129)])
    good = seed(service, ["marker healthy record"])[0]
    page1 = service.sync(128)
    assert len(page1["failures"]) == 128
    page2 = service.sync(2)
    assert len(page2["failures"]) == 1
    s = service.status()
    assert s["scanned_revision"] == s["source_revision"] == 130
    assert s["indexed_revision"] == 0 and s["pending_vectors"] == 129
    found = service.search_engineering("healthy", mode="hybrid", include_unknown=True)
    assert (
        found["actual_mode"] == "bm25" and found["degraded_reason"] == "DOCUMENT_EMBEDDINGS_PENDING"
    )
    assert found["hits"][0]["memory_id"] == good
    assert (
        len(service.search_engineering("FAIL_VECTOR", mode="bm25", include_unknown=True)["hits"])
        > 0
    )
    with service.connect() as c:
        assert (
            c.execute(
                "SELECT count(*) n FROM knowledge.memory_search_chunks WHERE generation_id=%s "
                "AND embedding IS NOT NULL",
                (gen,),
            ).fetchone()["n"]
            == 1
        )
    with engine.transaction() as c:
        c.execute(
            "UPDATE knowledge.memory_index_retries SET retry_at=now() WHERE generation_id=%s",
            (gen,),
        )
    service.encoder = Encoder()
    for _ in bad:
        assert service.step(gen)
    assert service.status()["indexed_revision"] == 130
    assert service.encoder.document_count == 129


def test_scope_and_mode_filter_before_bounded_candidates(engine):
    from uuid import uuid4

    cfg = engine.settings.model_copy(update={"memory_allow_unknown_sources": True})
    index = IndexService(cfg, Encoder(), engine=engine)
    seed(index, ["needle needle fixture"] * 65)
    live = seed(index, ["needle live"], source_mode="live")[0]
    unknown = seed(index, ["needle legacy"], source_mode=None)[0]
    from test_general_agent_ga01 import outcome_for, spec

    from mgar_v3.general_agent.contracts import TaskPlan
    from mgar_v3.memory.intelligence import MemoryIntelligence

    tasks = engine.general_tasks
    task = tasks.create(cfg.project_id, None, uuid4(), spec())
    tasks.save_plan(task.task_id, 1, 1, TaskPlan(task_revision=1, steps=("Read source",)))
    tasks.transition(task.task_id, 1, 2, "running")
    checking = tasks.transition(task.task_id, 1, 3, "verifying")
    tasks.finish(task.task_id, 1, checking.version, outcome_for(engine, checking))
    with engine.transaction() as c:
        sid = c.execute(
            "SELECT source_event_id FROM knowledge.memory_source_events "
            "WHERE source_type='general' AND envelope->>'task_id'=%s",
            (str(task.task_id),),
        ).fetchone()["source_event_id"]
    candidate = MemoryIntelligence(engine, cfg).extract(sid)[0]
    assert candidate["status"] == "accepted" and candidate["execution_mode"] == "host"
    host = candidate["formal_id"]
    response = index.sync(128)
    assert response["status"] == "ready"
    for mode, key in [("live", live), ("host", host)]:
        for arm in ("bm25", "dense", "hybrid"):
            trace = index.search_engineering(
                "needle fixture recorded", top_k=1, candidate_k=1, execution_mode=mode, mode=arm
            )
            assert [(r["source_mode"], r["memory_id"]) for r in trace["hits"]] == [(mode, key)]
    with pytest.raises(DomainError) as denied:
        IndexService(engine.settings, Encoder()).search_engineering(
            "needle", execution_mode="live", include_unknown=True
        )
    assert denied.value.code == "MEMORY_SOURCE_MODE_DENIED"
    visible = index.search_engineering("needle", execution_mode="live", include_unknown=True)
    from mgar_v3.memory.search_view import public_result

    exposed = public_result(visible, None)
    assert {r["memory_id"]: r["requires_reverification"] for r in exposed["hits"]} == {
        live: False, unknown: True,
    }
    assert (
        index.search_engineering(
            "choose actor=out-of-project recorded", top_k=1, execution_mode="host"
        )["hits"][0]["memory_id"]
        == host
    )


def test_reranker_failure_and_source_change_are_checked_outside_transactions(engine):
    from psycopg.pq import TransactionStatus

    index = IndexService(engine.settings, Encoder(), engine=engine)
    a, b = seed(index, ["reference one", "reference two"])
    assert index.sync(8)["status"] == "ready"

    class FailsAfterRevoke(Reranker):
        def rerank(self, query, documents):
            assert engine.connection.info.transaction_status == TransactionStatus.IDLE
            with engine.transaction() as c:
                c.execute(
                    "UPDATE knowledge.memory_records SET status='revoked',revoked_at=now(),"
                    "revoked_reason='owner' "
                    "WHERE memory_id=%s",
                    (a,),
                )
            raise DomainError("RERANKER_TIMEOUT", "test", 503)

    index.reranker = FailsAfterRevoke()
    trace = index.search_engineering("reference", mode="hybrid_rerank")
    assert trace["requested_mode"] == "hybrid_rerank" and trace["actual_mode"] == "hybrid"
    assert trace["degraded_reason"] == "RERANKER_TIMEOUT"
    assert [r["memory_id"] for r in trace["hits"]] == [b]
    assert "reranker_score" not in trace["hits"][0]


def test_source_revocation_during_embedding_cannot_publish_stale(engine):
    from psycopg.pq import TransactionStatus

    index = IndexService(engine.settings, Encoder(), engine=engine)
    key = seed(index, ["will revoke"])[0]
    gen = index.create()

    class Revokes(Encoder):
        def encode_documents(self, texts):
            result = super().encode_documents(texts)
            assert engine.connection.info.transaction_status == TransactionStatus.IDLE
            with engine.transaction() as c:
                c.execute(
                    "UPDATE knowledge.memory_records SET status='revoked',revoked_at=now(),"
                    "revoked_reason='owner' "
                    "WHERE memory_id=%s",
                    (key,),
                )
            return result

    index.encoder = Revokes()
    while index.step(gen):
        pass
    assert index.verify(gen)["eligible"] == 0
    with index.connect() as c:
        assert not c.execute(
            "SELECT 1 FROM knowledge.memory_search_chunks WHERE memory_id=%s", (key,)
        ).fetchone()


def test_index_cursor_api_is_bounded_and_uses_original_writer(engine):
    from uuid import uuid4

    from fastapi.testclient import TestClient

    from mgar_v3.api import create_app

    headers = {"X-MGAR-Token": engine.settings.local_token.get_secret_value()}
    index = IndexService(engine.settings, Encoder(), engine=engine)
    seed(index, ["one", "two", "three"])
    gen = index.create()
    first = index.sync(1, generation=gen)
    assert (
        first["processed"] == 1
        and first["status"] == "more"
        and first["cursor"]["pending_inputs"] == 2
    )
    assert index.sync(2, generation=gen)["status"] == "ready"
    with pytest.raises(DomainError) as denied:
        index.sync(1, generation=uuid4())
    assert denied.value.code == "MEMORY_GENERATION_UNKNOWN"
    app = create_app(engine.settings, engine=engine, run_background=False)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.post(
            "/api/v3/memory-intelligence/search", json={"query": "one"}
        ).status_code in (401, 403)
        assert (
            client.post(
                "/api/v3/memory-intelligence/index/sync", headers=headers, json={"batch_size": 129}
            ).status_code
            == 422
        )
        debug = client.post(
            "/api/v3/memory-intelligence/search",
            headers=headers,
            json={"query": "three", "mode": "bm25"},
        )
        assert debug.status_code == 200, debug.text
        assert debug.json()["actual_mode"] == "bm25"
        assert debug.json()["hits"][0]["source_mode"] == "fixture"


def test_unready_and_spoofed_providers_are_observable(engine):
    idx = IndexService(engine.settings, Encoder(), engine=engine)
    answer = idx.search_engineering("no generation", mode="hybrid")
    assert answer["requested_mode"] == "hybrid" and answer["actual_mode"] == "unavailable"
    assert answer["degraded_reason"] == "MEMORY_INDEX_NOT_READY" and answer["hits"] == []
    fake = Encoder()
    fake.model_id = "BAAI/bge-m3"
    with pytest.raises(DomainError) as wrong:
        IndexService(engine.settings, fake)
    assert wrong.value.code == "MEMORY_PROVIDER_MISMATCH"


def test_hydration_queries_do_not_scale_with_returned_hit_count(engine, monkeypatch):
    from contextlib import contextmanager

    index = IndexService(engine.settings, Encoder(), engine=engine)
    seed(index, [f"permitted receipt {i}" for i in range(9)])
    assert index.sync(32)["status"] == "ready"
    reads = []
    connect = index.connect

    class Counted:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, statement, *args):
            reads.append(statement)
            return self.conn.execute(statement, *args)

    @contextmanager
    def observed():
        with connect() as conn:
            yield Counted(conn)

    monkeypatch.setattr(index, "connect", observed)
    retriever = MemoryRetriever(engine.settings, engine=engine)
    retriever.index = index
    one = retriever.search_memory("receipt", top_k=1)
    num = len(reads)
    reads.clear()
    many = retriever.search_memory("receipt", top_k=8)
    assert len(one.hits) == 1 and len(many.hits) == 8
    assert len(reads) == num
    assert sum("AS record" in s for s in reads) == 1
    assert all(r.record.detail.kind == "semantic" for r in many.hits)


def test_replaced_engine_cannot_publish_old_inference(engine):
    from contextlib import closing

    import psycopg

    from mgar_v3.coordination.engine import Engine

    index = IndexService(engine.settings, Encoder(), engine=engine)
    key = seed(index, ["never published by the former writer"])[0]
    gen = index.create()

    class LosesSession(Encoder):
        def encode_documents(self, texts):
            result = super().encode_documents(texts)
            engine.close()
            return result

    index.encoder = LosesSession()
    with pytest.raises(psycopg.Error):
        index.step(gen)
    with closing(Engine(engine.settings, engine.artifacts)) as successor:
        resumed = IndexService(engine.settings, Encoder(), engine=successor)
        with successor.transaction() as c:
            assert not c.execute(
                "SELECT 1 FROM knowledge.memory_search_chunks WHERE memory_id=%s", (key,)
            ).fetchone()
        assert resumed.sync(1, generation=gen)["status"] == "ready"
        assert resumed.status()["indexed_revision"] == 1
        with successor.transaction() as c:
            assert (
                c.execute(
                    "SELECT count(*) n FROM knowledge.memory_search_chunks WHERE memory_id=%s",
                    (key,),
                ).fetchone()["n"]
                == 1
            )
