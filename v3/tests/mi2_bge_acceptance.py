"""Explicit MI2 real-weight gate. Run pytest tests/mi2_bge_acceptance.py."""

import math
import os
import socket
import struct
import tempfile
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from test_r4_knowledge import upload

from mgar_v3.domain import DomainError
from mgar_v3.knowledge.legacy import cleanup_legacy, inventory_legacy, rebuild_legacy
from mgar_v3.knowledge.store import Knowledge
from mgar_v3.rag.bge import BGEClient
from mgar_v3.rag.domain import Search
from mgar_v3.rag.embedding import FixtureEmbedding


def test_offline_real_dense_and_single_process(settings, tmp_path, monkeypatch):
    scratch = tmp_path / ("long-private-evaluation-worktree-" * 4)
    scratch.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    client = BGEClient(settings)
    assert len(os.fsencode(client.directory / "worker.sock")) < 108
    with monkeypatch.context() as other:
        other.setattr(tempfile, "tempdir", str(scratch / "another-evaluation"))
        assert BGEClient(settings).directory != client.directory
    texts = ["中文文档检索", "document search", "AnalysisMemory.record_working"]
    batch = client.encode_queries(texts)
    assert batch.signature == client.signature and not batch.truncated
    assert batch.token_counts == client.token_counts(texts)
    assert all(count >= 3 for count in batch.token_counts)
    assert all(len(v) == 1024 and abs(math.hypot(*v) - 1.0) < 1e-5 for v in batch.vectors)
    docs = client.encode_documents(texts)
    assert docs.vectors == batch.vectors
    assert len({tuple(v) for v in docs.vectors}) == 3

    def peer(_):
        with BGEClient(settings)._connect() as sock:
            pid, uid, _gid = struct.unpack(
                "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            return pid, uid

    with ThreadPoolExecutor(max_workers=3) as pool:
        peers = set(pool.map(peer, range(3)))
    assert len(peers) == 1 and next(iter(peers))[1] == os.getuid()


def test_limits_and_unavailable(settings, tmp_path):
    client = BGEClient(settings)
    for function in (client.encode_queries, client.encode_documents):
        with pytest.raises(DomainError) as error:
            function([])
        assert error.value.code == "EMBEDDING_EMPTY"
    for text, function, reason in [
        (" ", client.encode_queries, "EMBEDDING_EMPTY"),
        (" x" * 2000, client.encode_queries, "QUERY_TOO_LONG"),
        (" x" * 2000, client.encode_documents, "PASSAGE_TOO_LONG"),
    ]:
        with pytest.raises(DomainError) as error:
            function([text])
        assert error.value.code == reason
    client = BGEClient(settings.model_copy(update={"bge_model_path": tmp_path / "missing"}))
    with pytest.raises(DomainError) as error:
        client.doctor()
    assert error.value.code == "BGE_NOT_INSTALLED"
    bad = tmp_path / "corrupt-model"
    bad.mkdir()
    (bad / "Constant_7_attr__value").write_bytes(b"bad")
    client = BGEClient(settings.model_copy(update={"bge_model_path": bad}))
    with pytest.raises(DomainError) as error:
        client.doctor()
    assert error.value.code == "BGE_FILE_CORRUPT"


@pytest.mark.parametrize("legacy_dimension", [300, 384])
def test_ready_legacy_bge_rebuild_and_retirement(engine, trigger, legacy_dimension):
    class ArchivedEmbedding:
        # Recreate historical rows only while seeding this isolated migration test.
        dimension = legacy_dimension
        mode = "fixture"
        model_id = f"fixture-token-hash-v1:{legacy_dimension}"
        embed = FixtureEmbedding.embed

    engine.knowledge.embedder = ArchivedEmbedding()
    old = upload(engine)
    assert engine.knowledge.search(Search(query="legacy_cache"))["hits"]
    engine.knowledge = Knowledge(engine)
    config = engine.knowledge.config()
    assert (
        config["dimension"] == 1024 and config["embedding_signature"] == FixtureEmbedding.signature
    )
    assert config["embedding_signature"] != BGEClient(engine.settings).signature
    with pytest.raises(DomainError) as fixture_mismatch:
        engine.knowledge.search(Search(query="订单", snapshot_id=old))
    assert fixture_mismatch.value.code == "RETRIEVAL_MODEL_MISMATCH"
    assert [t["dimensions"] for t in inventory_legacy(engine)["targets"]] == [[legacy_dimension]]
    engine.settings.rag_mode = "local"
    engine.knowledge = Knowledge(engine)
    with pytest.raises(DomainError) as error:
        engine.knowledge.search(Search(query="订单", snapshot_id=old))
    assert error.value.code == "RETRIEVAL_MODEL_MISMATCH"
    pinned = engine.ingest(trigger).run_id
    engine.tools.requested_snapshots(pinned, [old])
    new = rebuild_legacy(engine, old)
    assert rebuild_legacy(engine, old) == new
    hit = engine.knowledge.search(Search(query="订单"))
    assert hit["snapshot_id"] == str(new)
    assert hit["hits"] and hit["embedding_mode"] == "bge_m3" and hit["reranker_mode"] == "disabled"
    manifest = inventory_legacy(engine)
    assert [t["dimensions"] for t in manifest["targets"]] == [[legacy_dimension]]
    assert manifest["legacy_vector_rows"] == 1
    assert {g["dimension"] for g in manifest["vector_inventory"]} == {legacy_dimension, 1024}
    with pytest.raises(DomainError) as error:
        cleanup_legacy(engine, manifest, execute=True)
    assert error.value.code == "SNAPSHOT_PINNED"
    engine.cancel(pinned)
    assert cleanup_legacy(engine, manifest, execute=False)["targets"][0]["state"] == "eligible"
    with psycopg.connect(
        engine.settings.database_url.get_secret_value(), autocommit=True
    ) as active:
        active.execute(
            "SELECT pg_advisory_lock_shared(hashtextextended(%s,0))", (f"knowledge-snapshot:{old}",)
        )
        with pytest.raises(DomainError) as error:
            cleanup_legacy(engine, manifest, execute=True)
        assert error.value.code == "SNAPSHOT_READERS_ACTIVE"
    done = cleanup_legacy(engine, manifest, execute=True)
    assert done["targets"][0]["state"] == "retired"
    assert done["cache_keys_in_traces"] == done["cache_keys_removed"] == 1
    assert (
        cleanup_legacy(engine, manifest, execute=True)["targets"][0]["state"] == "already_retired"
    )
    with engine.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM knowledge.snapshot_chunks "
                "WHERE vector_dims(embedding) <> 1024"
            ).fetchone()["n"]
            == 0
        )
        receipt = conn.execute(
            "SELECT membership FROM knowledge.snapshot_retirements WHERE snapshot_id=%s", (old,)
        ).fetchone()["membership"]
        assert len(receipt) == 1
        assert engine.artifacts.read(receipt[0]["hash"]).decode().endswith("去重。")
    inventory = inventory_legacy(engine)
    assert not inventory["targets"] and inventory["legacy_vector_rows"] == 0
