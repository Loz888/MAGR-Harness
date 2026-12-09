"""Real PostgreSQL/pgvector contract tests. The deterministic encoder is engineering-only."""

import hashlib
import math
from uuid import UUID, uuid4

import pytest
from mi2_index_fixtures import Encoder

from mgar_v3.domain import DomainError
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.index_cli import inventory


def seed(index, bodies, *, repo=None, source_mode="fixture"):
    from test_v33_memory_schema import _scope

    settings = index.settings
    job = sid = None
    if source_mode is not None:
        repo = repo or index.namespace[2]
        tid, rid = _scope(settings, repository=repo)
        with index.connect() as c:
            c.execute("UPDATE app.runs SET execution_mode=%s WHERE run_id=%s", (source_mode, rid))
            sid = c.execute(
                "INSERT INTO knowledge.memory_source_events(source_key,source_type,"
                "project_id,repository,actor,task_family_id,run_id,ticket_id,outcome,envelope) "
                "VALUES(%s,'synthetic-index-test',%s,%s,%s,%s,%s,%s,'success','{}') "
                "RETURNING source_event_id",
                (str(rid), settings.project_id, repo, settings.local_actor, str(tid), rid, tid),
            ).fetchone()["source_event_id"]
            job = c.execute(
                "UPDATE knowledge.memory_jobs SET status='completed' WHERE source_event_id=%s "
                "RETURNING job_id",
                (sid,),
            ).fetchone()["job_id"]
    ids = []
    with index.connect() as c:
        for body in bodies:
            ident = uuid4()
            ids.append(ident)
            h = index.cas.put(body.encode())
            c.execute(
                "INSERT INTO app.artifacts(content_hash,byte_count) VALUES(%s,%s) ON "
                "CONFLICT DO NOTHING",
                (h, len(body.encode())),
            )
            c.execute(
                "INSERT INTO knowledge.memory_records(memory_id,memory_kind,project_id,"
                "repository,actor,scope_kind,scope_key,subject_key,summary_hash,confidence,"
                "verification_status) VALUES (%s,'semantic',%s,%s,%s,'repository',%s,%s,%s,"
                "0.8,'supported')",
                (
                    ident,
                    index.settings.project_id,
                    repo or index.namespace[2],
                    index.namespace[-1],
                    repo or index.namespace[2],
                    str(ident),
                    h,
                ),
            )
            c.execute("INSERT INTO knowledge.memory_semantic VALUES(%s,'s','p','v')", (ident,))
            if sid:
                cand = c.execute(
                    "INSERT INTO knowledge.memory_candidates(job_id,ordinal,payload,status) "
                    "VALUES(%s,%s,'{}','accepted') RETURNING "
                    "candidate_id",
                    (job, len(ids)),
                ).fetchone()["candidate_id"]
                c.execute(
                    "INSERT INTO knowledge.memory_payloads_v2 VALUES(%s,%s,%s,'{}')",
                    (ident, cand, sid),
                )
    return ids


def build(index):
    gen = index.create()
    while index.step(gen):
        pass
    result = index.verify(gen)
    index.activate(gen, None)
    return gen, result


def test_complete_corpus_and_body_only_tail(settings, engine):
    enc = Encoder()
    index = IndexService(settings, enc, engine=engine)
    ids = seed(index, ["alpha " * 180 + "VOLCANO_MARKER"] + ["other"] * 255)
    gen, manifest = build(index)
    assert manifest["eligible"] == 256
    assert manifest["chunks"] > 256
    assert index.status()["indexed_revision"] == 256
    before = enc.document_count
    mode = index.search_engineering("VOLCANO_MARKER", top_k=8, mode="hybrid")
    hit = next(r for r in mode["hits"] if r["memory_id"] == ids[0])
    assert hit["ordinal"] >= 1 and hit["lexical_rank"] == 1
    assert hit["rrf_score"] == pytest.approx(
        1 / 61 + (1 / (60 + hit["dense_rank"]) if hit["dense_rank"] else 0)
    )
    assert enc.query_count == 1 and enc.document_count == before
    assert len({h["memory_id"] for h in mode["hits"]}) == len(mode["hits"])
    assert inventory(index)["namespaces"][0]["eligible"] == 256
    assert mode["generation_id"] == str(gen)


def test_source_fence_failure_watermark_and_rebuild(settings, engine):
    index = IndexService(settings, Encoder(), engine=engine)
    original = seed(index, ["first"])[0]
    gen, _ = build(index)
    broken, later = seed(index, ["second", "third"])
    h = hashlib.sha256(b"second").hexdigest()
    index.cas.path(h).unlink()
    with pytest.raises(DomainError, match="Artifact"):
        index.step(gen)
    with pytest.raises(DomainError) as wait:
        index.wait(3, 0)
    assert wait.value.code == "MEMORY_INDEX_NOT_READY"
    assert index.status()["indexed_revision"] == 1
    index.cas.put(b"second")
    replacement = index.create()
    assert replacement != gen
    with index.connect() as c:
        c.execute(
            "UPDATE knowledge.memory_records SET status='revoked',revoked_at=now(),"
            "revoked_reason='test' WHERE memory_id=%s",
            (original,),
        )
    assert not index.search_engineering("first")["hits"]
    while index.step(replacement):
        pass
    manifest = index.verify(replacement)
    assert {UUID(row["memory_id"]) for row in manifest["documents"]} == {broken, later}
    assert index.search_engineering("second", evaluation_generation=replacement)["hits"]
    index.activate(replacement, gen)
    index.cleanup(gen)
    assert index.status()["generation_id"] == replacement
    index.encoder.signature = "other-1024"
    result = index.search_engineering("second", mode="hybrid")
    assert result["actual_mode"] == "bm25"
    assert result["degraded_reason"] == "MEMORY_INDEX_SIGNATURE_MISMATCH"
    assert all(h["dense_score"] is None for h in result["hits"])


def test_bm25_formula(settings, engine):
    from mgar_v3.rag.text import terms

    index = IndexService(settings, Encoder(), engine=engine)
    matched, _ = seed(index, ["needle needle", "different"])
    gen, _ = build(index)
    replacement = index.create()
    while index.step(replacement):
        pass
    result = index.search_engineering("needle needle", mode="bm25")
    assert result["generation_id"] == str(gen)
    [hit] = result["hits"]
    with index.connect() as c:
        rows = c.execute(
            "SELECT c.memory_id,c.body,c.doc_length,c.ordinal,d.version "
            "FROM knowledge.memory_search_chunks c JOIN knowledge.memory_search_documents d "
            "USING (generation_id,memory_id) WHERE c.generation_id=%s",
            (gen,),
        ).fetchall()
    row = next(r for r in rows if r["memory_id"] == matched)
    assert hit["memory_id"] == matched
    assert (hit["version"], hit["ordinal"]) == (row["version"], row["ordinal"])
    assert hit["content_hash"] == hashlib.sha256(row["body"].encode()).hexdigest()
    tf = terms(row["body"]).count("needle")
    avg = sum(r["doc_length"] for r in rows) / 2
    expected = math.log(2) * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * row["doc_length"] / avg))
    assert hit["lexical_score"] == pytest.approx(expected)
    assert hit["rrf_score"] == pytest.approx(1 / 61)


def test_worker_consumes_other_authorized_repo_and_rollback(settings, engine):
    index = IndexService(settings, Encoder(), engine=engine)
    seed(index, ["x"], repo="example/other")
    for _ in range(4):
        index.run_once()
    other = ["engineering", settings.project_id, "example/other", settings.local_actor]
    assert index.status(other)["indexed_revision"] == 1
    assert index.status()["generation_id"] is None
    with pytest.raises(RuntimeError), index.connect() as c:
        c.execute(
            "SELECT knowledge.memory_changed(%s::jsonb,%s)",
            ('["engineering","other","repo","actor"]', uuid4()),
        )
        raise RuntimeError("rollback")
    with index.connect() as c:
        assert not c.execute(
            "SELECT 1 FROM knowledge.memory_namespace_revisions WHERE namespace->>1='other'"
        ).fetchone()


def test_ann_execution_plan_with_scope_filter(settings, engine, tmp_path):
    import json
    from pathlib import Path

    from psycopg.types.json import Jsonb

    index = IndexService(settings, Encoder(), engine=engine)
    seed(index, [f"indexed entry {i}" for i in range(192)])
    gen, _ = build(index)
    with index.connect() as c:
        c.execute("ANALYZE knowledge.memory_search_chunks")
        eligible = (
            "SELECT s.memory_id,s.version FROM knowledge.memory_index_sources s "
            "JOIN knowledge.memory_search_documents d USING(memory_id,version) "
            "WHERE d.generation_id=%s AND s.namespace=%s"
        )
        args = [gen, Jsonb(index.namespace)]
        vec = "[" + ",".join(map(str, index.encoder.encode_queries(["entry"]).vectors[0])) + "]"
        sql, params = index._ann_query(c, eligible, args, gen, vec)
        plan = c.execute(
            "EXPLAIN (ANALYZE, COSTS, BUFFERS, FORMAT JSON) " + sql, params
        ).fetchone()["QUERY PLAN"]

    document_rows = 0

    def summarize(node):
        nonlocal document_rows
        if node.get("Relation Name") == "memory_search_documents":
            document_rows += node["Actual Rows"] * node["Actual Loops"]
        return {
            k: v
            for k, v in node.items()
            if k
            in (
                "Node Type",
                "Index Name",
                "Actual Rows",
                "Actual Loops",
                "Actual Total Time",
                "Shared Hit Blocks",
            )
        } | {"Plans": [summarize(n) for n in node.get("Plans", [])]}

    details = summarize(plan[0]["Plan"])
    evidence = Path("evidence/.local/mi2-index") / f"ann-plan-{uuid4()}.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(json.dumps(details, indent=2))
    assert "memory_search_cosine" in json.dumps(details)
    # All 192 documents qualify. Authorizing the nearest 100 should only read
    # their document versions, without materializing the complete authorized set.
    assert 0 < document_rows < 192
    result = index.search_engineering("entry", mode="dense", candidate_k=100, dense_path="ann")
    assert result["dense_path"] == "ann"
    assert len(result["dense_chunk_ids"]) == 100


def test_late_commit_cannot_leapfrog_namespace_revision(settings, engine):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from psycopg.types.json import Jsonb

    index = IndexService(settings, Encoder(), engine=engine)
    ns = Jsonb(index.namespace)
    with index.connect() as first, ThreadPoolExecutor(max_workers=1) as pool:
        first.execute("SELECT knowledge.memory_changed(%s,%s)", (ns, uuid4()))
        entered = Event()

        def later():
            with index.connect() as second:
                entered.set()
                second.execute("SELECT knowledge.memory_changed(%s,%s)", (ns, uuid4()))

        pending = pool.submit(later)
        assert entered.wait(5)
        try:
            with pytest.raises(TimeoutError):
                pending.result(timeout=0.15)
            assert index.status()["source_revision"] == 0
        finally:
            first.commit()
        pending.result(timeout=5)
    assert index.status()["source_revision"] == 2


def test_old_reader_drains_before_cutover_and_cleanup(settings, engine, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    index = IndexService(settings, Encoder(), engine=engine)
    seed(index, ["edition one"])
    old, _ = build(index)
    new = index.create()
    while index.step(new):
        pass
    index.verify(new)
    bound, resume = Event(), Event()
    original = index._bm25

    def held(*args):
        bound.set()
        assert resume.wait(10)
        return original(*args)

    monkeypatch.setattr(index, "_bm25", held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reader = pool.submit(index.search_engineering, "edition")
        assert bound.wait(5)

        def switch():
            index.activate(new, old)
            index.cleanup(old)

        writer = pool.submit(switch)
        try:
            with pytest.raises(TimeoutError):
                writer.result(timeout=0.15)
        finally:
            resume.set()
        assert reader.result(timeout=5)["generation_id"] == str(old)
        writer.result(timeout=5)
    assert index.search_engineering("edition")["generation_id"] == str(new)


def test_permission_removal_stops_indexing_and_regrant_rebuilds(engine, monkeypatch):
    from mi2_index_fixtures import drain_personal
    from test_general_agent_ga10 import fact
    from test_general_agent_ga10 import seed as accounts

    alice, _, memberships = accounts(engine)
    item = engine.personal_memory.create(alice, fact("north", "Retention", "7 days"))
    encoder = drain_personal(engine, monkeypatch)
    service = IndexService(engine.settings, encoder, engine=engine)
    ns = ["personal", engine.settings.project_id, str(alice)]
    gen = service.status(ns)["generation_id"]
    assert gen is not None
    with engine.transaction() as conn:
        conn.execute(
            "UPDATE app.harness_project_memberships SET revoked_at=now() WHERE membership_id=%s",
            (memberships[alice, "north"],),
        )
    with pytest.raises(DomainError):
        engine.personal_memory.recall(alice, project="north", query="Retention")
    assert service.status(ns)["source_revision"] > service.status(ns)["indexed_revision"]
    while service.run_once():
        pass
    assert service.verify(gen)["eligible"] == 0
    with engine.transaction() as c:
        c.execute(
            "UPDATE app.harness_project_memberships SET revoked_at=NULL WHERE membership_id=%s",
            (memberships[alice, "north"],),
        )
    while service.run_once():
        pass
    assert engine.personal_memory.recall(alice, project="north", query="Retention") == [item]


def test_expiration_hides_parent_and_removes_derived_chunks_once(engine, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from mi2_index_fixtures import drain_personal
    from test_general_agent_ga10 import fact
    from test_general_agent_ga10 import seed as accounts

    alice, _, _ = accounts(engine)
    item = engine.personal_memory.create(
        alice,
        fact("north", "retention", "seven").model_copy(
            update={"valid_until": datetime.now(UTC) + timedelta(days=1)}
        ),
    )
    encoder = drain_personal(engine, monkeypatch)
    service = IndexService(engine.settings, encoder, engine=engine)
    ns = ["personal", engine.settings.project_id, str(alice)]
    before = service.status(ns)
    assert engine.personal_memory.recall(alice, project="north", query="seven") == [item]
    # Exercise the real database validity predicate without a wall-clock race.
    with engine.transaction() as c:
        c.execute(
            "UPDATE app.personal_memory_versions SET valid_until=now()-interval '1 min' "
            "WHERE memory_id=%s AND version=1",
            (item.memory_id,),
        )
    assert engine.personal_memory.recall(alice, project="north", query="seven") == []
    assert service.run_once()
    assert service.verify(before["generation_id"])["eligible"] == 0
    assert not service.run_once()
    assert service.status(ns)["source_revision"] == before["source_revision"] + 1


def test_unpublished_source_fails_closed_and_never_encodes_invalid_cas(settings, engine):
    index = IndexService(settings, Encoder(), engine=engine)
    ids = seed(index, ["intact"])
    gen = index.create()
    idx = hashlib.sha256(b"intact").hexdigest()
    index.cas.path(idx).write_bytes(b"damaged")
    with pytest.raises(DomainError) as exc:
        index.step(gen)
    assert exc.value.code == "ARTIFACT_CORRUPTED"
    assert index.encoder.document_count == 0
    with pytest.raises(DomainError) as err:
        index.verify(gen)
    assert err.value.code == "MEMORY_INDEX_NOT_READY"
    with index.connect() as c:
        assert (
            c.execute(
                "SELECT memory_id FROM knowledge.memory_index_inputs WHERE generation_id=%s", (gen,)
            ).fetchone()["memory_id"]
            == ids[0]
        )


def test_pre_activation_verify_rechecks_source_bytes(settings, engine):
    index = IndexService(settings, Encoder(), engine=engine)
    seed(index, ["original"])
    generation = index.create()
    assert index.step(generation)
    key = hashlib.sha256(b"original").hexdigest()
    index.cas.path(key).unlink()
    with pytest.raises(DomainError) as exc:
        index.verify(generation)
    assert exc.value.code == "ARTIFACT_MISSING"
    with pytest.raises(DomainError) as blocked:
        index.activate(generation, None)
    assert blocked.value.code == "MEMORY_ACTIVATION_CONFLICT"


def test_query_bind_after_encoding_sees_whole_new_generation(settings, engine):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    encoder = Encoder()
    service = IndexService(settings, encoder, engine=engine)
    seed(service, ["receipt"])
    old, _ = build(service)
    new = service.create()
    while service.step(new):
        pass
    service.verify(new)
    waiting, resume = Event(), Event()
    original = encoder.encode_queries

    def pause(texts):
        waiting.set()
        assert resume.wait(10)
        return original(texts)

    encoder.encode_queries = pause
    with ThreadPoolExecutor(max_workers=1) as pool:
        query = pool.submit(service.search_engineering, "receipt", mode="hybrid")
        assert waiting.wait(5)
        try:
            service.activate(new, old)
            service.cleanup(old)
        finally:
            resume.set()
        result = query.result(timeout=10)
    assert result["generation_id"] == str(new)
    assert len(result["hits"]) == 1 and "receipt" in result["hits"][0]["snippet"]
    assert encoder.query_count == 1


def test_reader_restarts_snapshot_after_generation_update_without_reencoding(settings, engine):
    import time
    from concurrent.futures import ThreadPoolExecutor

    encoder = Encoder()
    index = IndexService(settings, encoder, engine=engine)
    ids = seed(index, ["visible"])
    generation, _ = build(index)
    with ThreadPoolExecutor(max_workers=1) as pool, index.connect() as writer:
        writer.execute(
            "UPDATE knowledge.memory_index_generations SET next_attempt=NULL "
            "WHERE generation_id=%s",
            (generation,),
        )
        ticket = pool.submit(index.search_engineering, "visible", mode="hybrid")
        with index.connect() as observer:
            observer.autocommit = True
            owner = writer.info.backend_pid
            until = time.monotonic() + 8
            waiting = False
            while time.monotonic() < until and not waiting:
                waiting = bool(
                    observer.execute(
                        "SELECT 1 FROM pg_stat_activity WHERE %s=ANY(pg_blocking_pids(pid))",
                        (owner,),
                    ).fetchone()
                )
                if not waiting:
                    time.sleep(0.02)
        writer.commit()
        assert waiting, "The reader must actually contend for the generation row"
        result = ticket.result(timeout=8)
    assert result["generation_id"] == str(generation)
    assert [hit["memory_id"] for hit in result["hits"]] == ids
    assert encoder.query_count == result["query_embedding_count"] == 1


@pytest.mark.parametrize("defect", ["dimensions", "zero", "nan", "missing"])
def test_invalid_document_vectors_cannot_publish_or_switch(settings, engine, defect):
    index = IndexService(settings, Encoder(), engine=engine)
    seed(index, ["trusted"])
    active, _ = build(index)
    damaged = seed(index, ["pending"])[0]
    candidate = index.create()

    class Broken(Encoder):
        def encode_documents(self, texts):
            batch = super().encode_documents(texts)
            if defect == "dimensions":
                batch.vectors[0] = [1.0] * 384
            elif defect == "zero":
                batch.vectors[0] = [0.0] * 1024
            elif defect == "nan":
                batch.vectors[0][0] = math.nan
            else:
                batch.vectors.pop()
            return batch

    index.encoder = Broken()
    for gen in (active, candidate):
        with pytest.raises(DomainError) as err:
            index.step(gen)
        assert err.value.code == (
            "MEMORY_ENCODER_MISMATCH" if defect == "missing" else "MEMORY_VECTOR_INVALID"
        )
    with pytest.raises(DomainError) as incomplete:
        index.verify(candidate)
    assert incomplete.value.code == "MEMORY_INDEX_NOT_READY"
    with pytest.raises(DomainError) as unswitched:
        index.activate(candidate, active)
    assert unswitched.value.code == "MEMORY_ACTIVATION_CONFLICT"
    assert index.status()["generation_id"] == active
    assert index.status()["indexed_revision"] == 1
    assert index.status()["source_revision"] == 2
    with index.connect() as c:
        assert not c.execute(
            "SELECT 1 FROM knowledge.memory_search_chunks WHERE memory_id=%s AND embedding IS NOT "
            "NULL",
            (damaged,),
        ).fetchone()
        assert c.execute(
            "SELECT 1 FROM knowledge.memory_search_chunks WHERE memory_id=%s "
            "AND generation_id=%s AND embedding IS NULL",
            (damaged, active),
        ).fetchone()
        assert (
            c.execute(
                "SELECT count(*) n FROM knowledge.memory_index_inputs WHERE generation_id=%s",
                (candidate,),
            ).fetchone()["n"]
            == 2
        )


def test_locked_bge_normalization_and_whitespace_preserve_all_chunks(settings, engine):
    from mgar_v3.memory.hybrid import CONFIG_HASH, INITIAL_BGE_CONFIG_HASH

    index = IndexService(settings, engine=engine)
    text = "prefix" + " " * 1600 + "\n" + "\ufdfa" * 400 + "\nTAIL"
    assert index.encoder.token_counts(["\ufdfa" * 400])[0] > 1024
    key = seed(index, [text])[0]
    gen, result = build(index)
    with index.connect() as c:
        chunks = c.execute(
            "SELECT body,start_char,token_count,vector_dims(embedding) dimension "
            "FROM knowledge.memory_search_chunks WHERE generation_id=%s AND memory_id=%s "
            "ORDER BY ordinal",
            (gen, key),
        ).fetchall()
    reconstructed = "".join(p["body"] for p in chunks)
    assert reconstructed.endswith(text)
    assert (
        hashlib.sha256(reconstructed.encode()).hexdigest()
        == (result["documents"][0]["projection_hash"])
    )
    assert all(p["body"].strip() and 0 < p["token_count"] <= 1024 for p in chunks)
    assert {p["dimension"] for p in chunks} == {1024}
    assert [p["start_char"] for p in chunks] == [
        sum(len(c["body"]) for c in chunks[:i]) for i in range(len(chunks))
    ]
    assert result["config_hash"] == CONFIG_HASH != INITIAL_BGE_CONFIG_HASH
    with pytest.raises(DomainError) as old:
        index._prepare([text], [], config_hash=INITIAL_BGE_CONFIG_HASH)
    assert old.value.code in {"PASSAGE_TOO_LONG", "EMBEDDING_EMPTY"}
    ordinary = "punctuation and words " * 32
    before = index._prepare([ordinary], [], config_hash=INITIAL_BGE_CONFIG_HASH)
    after = index._prepare([ordinary], [], config_hash=CONFIG_HASH)
    assert before == after


def test_self_consistent_packets_swapped_between_sources_fail_verification(settings, engine):
    from psycopg import sql

    index = IndexService(settings, Encoder(), engine=engine)
    alice, bob = seed(index, ["red source bytes", "blue source bytes"])
    generation = index.create()
    while index.step(generation):
        pass
    index.verify(generation)
    # Simulate a builder associating complete content, hashes, lexical and dense
    # packets with the opposite identities. All local packet checks still agree.
    tables = ["memory_search_documents", "memory_search_chunks", "memory_term_postings"]
    with index.connect() as conn:
        for table in tables:
            copy = sql.Identifier("saved_" + table)
            original = sql.Identifier("knowledge", table)
            conn.execute(
                sql.SQL(
                    "CREATE TEMP TABLE {} ON COMMIT DROP AS SELECT * FROM {} WHERE generation_id=%s"
                ).format(copy, original),
                (generation,),
            )
            conn.execute(
                sql.SQL(
                    "UPDATE {} SET memory_id=CASE WHEN memory_id=%s THEN %s::uuid ELSE %s::uuid END"
                ).format(copy),
                (alice, bob, alice),
            )
        conn.execute(
            "DELETE FROM knowledge.memory_search_documents WHERE generation_id=%s", (generation,)
        )
        for table in tables:
            conn.execute(
                sql.SQL("INSERT INTO {} SELECT * FROM {}").format(
                    sql.Identifier("knowledge", table), sql.Identifier("saved_" + table)
                )
            )
    with pytest.raises(DomainError) as rejected:
        index.verify(generation)
    assert rejected.value.code == "MEMORY_SOURCE_PROJECTION_MISMATCH"
    with pytest.raises(DomainError) as not_published:
        index.activate(generation, None)
    assert not_published.value.code == "MEMORY_ACTIVATION_CONFLICT"


def test_incremental_projection_failure_is_counted_before_document_materialization(engine):
    index = IndexService(engine.settings, Encoder(), engine=engine)
    key = seed(index, ["readable receipt"])[0]
    gen, _ = build(index)
    seed(index, ["unreadable update"])
    index.cas.path(hashlib.sha256(b"unreadable update").hexdigest()).unlink()
    with pytest.raises(DomainError):
        index.step(gen)
    trace = index.search_engineering("readable", mode="hybrid")
    assert trace["pending_vectors"] == trace["pending_projections"] == 1
    assert (
        trace["actual_mode"] == "bm25" and trace["degraded_reason"] == "DOCUMENT_PROJECTION_PENDING"
    )
    assert trace["coverage_status"] == "projection_incomplete"
    assert [h["memory_id"] for h in trace["hits"]] == [key]
    assert trace["indexed_revision"] == 1 and trace["source_revision"] == 2
    assert (
        index.search_engineering("readable", mode="bm25", execution_mode="live")[
            "pending_projections"
        ]
        == 0
    )
