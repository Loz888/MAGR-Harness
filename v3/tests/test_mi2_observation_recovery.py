"""A completed observation is deduplicated across lease expiry and independent of indexing."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from test_memory_candidate_governance import source

from mgar_v3.domain import DomainError
from mgar_v3.memory.intelligence import MemoryIntelligence
from mgar_v3.memory.maintenance import recover_one


def test_lease_takeover_fences_old_worker_without_replaying_business_task(
    engine, settings, monkeypatch,
):
    run, sid = source(settings)
    other = settings.model_copy(update={"repository": "other/example"})
    assert recover_one(engine, other) is None
    holding, release = Event(), Event()
    original = MemoryIntelligence.extract

    def paused(self, *args, **kwargs):
        if not holding.is_set():
            holding.set()
            assert release.wait(30)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(MemoryIntelligence, "extract", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        expired = pool.submit(recover_one, engine, settings)
        try:
            assert holding.wait(15)
            assert recover_one(engine, settings) is None
            with engine.transaction() as conn:
                conn.execute(
                    "UPDATE knowledge.memory_observation_recovery SET next_attempt_at=now() "
                    "WHERE source_event_id=%s", (sid,),
                )
            takeover = recover_one(engine, other, all_repositories=True)
            assert takeover and takeover["status"] == "complete", takeover
        finally:
            release.set()
        with pytest.raises(DomainError) as caught:
            expired.result(15)
        assert caught.value.code == "MEMORY_RECOVERY_FENCED"
    assert recover_one(engine, settings) is None
    with engine.transaction() as conn:
        assert conn.execute(
            "SELECT attempt,state FROM knowledge.memory_observation_recovery WHERE "
            "source_event_id=%s", (sid,),
        ).fetchone() == {"attempt": 2, "state": "complete"}
        assert conn.execute(
            "SELECT count(*) n FROM knowledge.review_candidates WHERE source_event_id=%s "
            "AND status='accepted'", (sid,),
        ).fetchone()["n"] == 1
        assert conn.execute(
            "SELECT count(*) n FROM app.verdicts WHERE run_id=%s", (run,),
        ).fetchone()["n"] == 1
        assert not conn.execute("SELECT 1 FROM knowledge.memory_model_calls").fetchone()
