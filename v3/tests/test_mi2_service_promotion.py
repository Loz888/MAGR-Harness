"""Legacy automatic promotion remains fenced. The v2 HTTP lifecycle is in test_mi2_recipe_execution."""

import json

import httpx

from mgar_v3.memory import jobs

FACT = "Deterministic offline fixture used by RepoSage engineering tests."


def _reply(model, value):
    return httpx.Response(
        200,
        json={
            "id": "fixture-t55",
            "model": model,
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            "choices": [
                {
                    "message": {"role": "assistant", "content": json.dumps(value)},
                    "finish_reason": "stop",
                }
            ],
        },
    )


def test_legacy_promotion_is_fenced_before_any_provider_call(settings):
    from uuid import uuid4

    import pytest
    from test_mi2_admission import _run, _verdict

    run = _run(settings, "Check the legacy promotion fence.")
    _verdict(settings, run)
    with jobs.connect(settings) as conn:
        row = conn.execute(
            "SELECT source_event_id FROM knowledge.memory_source_events WHERE "
            "source_type='verdict' AND run_id=%s",
            (run,),
        ).fetchone()
        job = conn.execute(
            "INSERT INTO knowledge.memory_jobs(source_event_id,job_type,input_hash) "
            "VALUES(%s,'promote',%s) RETURNING job_id",
            (row["source_event_id"], uuid4().hex),
        ).fetchone()
    assert jobs.process_one(
        settings,
        job_id=job["job_id"],
        job_type="promote",
        send=lambda *_: pytest.fail("Published a legacy promotion request"),
    )
    with jobs.connect(settings) as conn:
        item = conn.execute(
            "SELECT status,reason FROM knowledge.memory_jobs WHERE job_id=%s", (job["job_id"],)
        ).fetchone()
        assert item == {"status": "blocked", "reason": "MEMORY_OWNER_REVIEW_REQUIRED"}
        assert not conn.execute(
            "SELECT 1 FROM knowledge.memory_model_calls WHERE job_id=%s", (job["job_id"],)
        ).fetchone()
        assert not conn.execute("SELECT 1 FROM knowledge.memory_active_procedures").fetchone()
