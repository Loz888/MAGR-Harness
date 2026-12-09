"""PG, pgvector and the actual proposal HTTP boundary for advisory semantic matches."""

import pytest
from fastapi.testclient import TestClient
from test_memory_candidate_governance import ORIGIN, PREFIX, binding, owners, proposed
from test_mi2_admission import _run, _verdict

from mgar_v3.api import create_app
from mgar_v3.memory import jobs, merge_suggestions
from mgar_v3.memory.hybrid import IndexService
from mgar_v3.memory.intelligence import MemoryIntelligence
from mgar_v3.memory.intelligence_models import LifecycleInput, ReviewInput


@pytest.mark.parametrize("use_real", [False, True], ids=["fixture-encoder", "pinned-bge-m3"])
def test_scoped_dense_suggestions_are_read_only(settings, engine, monkeypatch, use_real):
    from mi2_index_fixtures import Encoder

    class SameVector(Encoder):
        model_id = "explicit-neighbor-fixture"

        def _encode(self, texts):
            return super()._encode(["same vector"] * len(texts))

    index = IndexService(settings, None if use_real else SameVector(), engine=engine)
    monkeypatch.setattr(merge_suggestions, "IndexService", lambda *a, **k: index)
    svc = MemoryIntelligence(engine, settings)
    cookie, csrf = owners(engine)

    def add(subject, *, value="3.12", prefix="", approve=True, mode="fixture", commit="a" * 40):
        text = (
            prefix + "The checked Python package metadata and its interpreter compatibility "
            "table give the supported version for standard installations. The runtime is " + value
        )
        rid = _run(settings, "read the pinned runtime package metadata")
        with engine.transaction() as conn:
            conn.execute("UPDATE app.runs SET execution_mode=%s WHERE run_id=%s", (mode, rid))
            conn.execute(
                "UPDATE app.repo_analysis_runs SET execution_mode=%s,resolved_commit=%s "
                "WHERE run_id=%s",
                (mode, commit, rid),
            )
        _verdict(settings, rid, text)
        with jobs.connect(settings) as conn:
            sid = conn.execute(
                "SELECT source_event_id FROM knowledge.memory_source_events WHERE run_id=%s", (rid,)
            ).fetchone()["source_event_id"]
        candidate = svc.propose(sid, proposed(text, subject), "runtime")
        assert candidate["status"] == "awaiting_approval"
        if approve:
            return svc.review(
                candidate["candidate_id"],
                ReviewInput(**binding(candidate), decision="approve", reason="Inspected manifest."),
                cookie=cookie,
                csrf=csrf,
            )
        return candidate

    reference = add("component-runtime")
    add("other-mode", prefix="Evaluation. ", mode="live")
    add("other-revision", prefix="Earlier commit. ", commit="b" * 40)
    add("different-value", value="3.11")
    add("same-exact-text", prefix="Current commit. ")
    candidate = add("canonical-package-runtime", prefix="Current commit. ", approve=False)

    with TestClient(create_app(settings, engine, run_background=False), base_url=ORIGIN) as web:
        headers = {"X-MGAR-Token": settings.local_token.get_secret_value()}
        url = PREFIX + "/candidates/" + str(candidate["candidate_id"])
        params = {"include_merge_suggestions": "true"}

        def get():
            response = web.get(url, headers=headers, params=params)
            assert response.status_code == 200, response.text
            return response.json()["merge_suggestions"]

        assert "merge_suggestions" not in web.get(url, headers=headers).json()
        assert get()["status"] == "unavailable"
        assert (
            web.get(url, headers=headers, params={**params, "repository": "other/repo"}).status_code
            == 404
        )
        generation = index.create()
        while index.step(generation):
            pass
        index.verify(generation)
        index.activate(generation, None)

        def state():
            with engine.transaction() as conn:
                return (
                    conn.execute(
                        "SELECT memory_id,status,verification_status FROM "
                        "knowledge.memory_records ORDER BY memory_id"
                    ).fetchall(),
                    conn.execute(
                        "SELECT candidate_id,revision,status,formal_id FROM "
                        "knowledge.review_candidates ORDER BY candidate_id"
                    ).fetchall(),
                    conn.execute("SELECT count(*) AS n FROM knowledge.memory_reviews").fetchone(),
                    conn.execute(
                        "SELECT count(*) AS n FROM knowledge.memory_governance_events"
                    ).fetchone(),
                    conn.execute(
                        "SELECT count(*) AS n FROM knowledge.memory_index_changes"
                    ).fetchone(),
                )

        before = state()
        result = get()
        assert result["status"] == "ready" and result["generation_id"] == str(generation), result
        assert [r["memory_id"] for r in result["items"]] == [str(reference["formal_id"])], result
        item = result["items"][0]
        assert item["cosine_similarity"] >= result["minimum_cosine"]
        assert item["revision"] == reference["revision"] and item["version"] >= 1
        assert state() == before
        print(
            "merge_review", index.encoder.model_id, item["cosine_similarity"], len(result["items"])
        )
        with monkeypatch.context() as m:

            def offline(text):
                raise OSError("encoding unavailable")

            m.setattr(index.encoder, "encode_queries", offline)
            assert get() == {
                "status": "unavailable",
                "minimum_cosine": 0.8,
                "items": [],
                "reason": "OSError",
            }
        svc.lifecycle(
            reference["formal_id"],
            LifecycleInput(operation="stale", expected_status="active", reason="Recheck version."),
            cookie=cookie,
            csrf=csrf,
        )
        assert get()["items"] == []
        with engine.transaction() as conn:
            conn.execute(
                "UPDATE knowledge.review_candidates SET expires_at=now()-interval '1 day' "
                "WHERE candidate_id=%s",
                (candidate["candidate_id"],),
            )
        assert get()["status"] == "ineligible"
