"""Opt-in pytest recorder for the isolated MI2 writer suite."""

import json
import os
import re
from contextlib import ExitStack
from pathlib import Path

import pytest

from mgar_v3.memory.jobs import connect

QUERIES = {
    "writer-results": (
        "SELECT j.job_type,j.status job_status,j.reason job_reason,s.source_hash,"
        "c.ordinal,c.status admission,c.reason,m.memory_kind,m.verification_status "
        "FROM knowledge.memory_jobs j JOIN knowledge.memory_source_events s USING(source_event_id) "
        "LEFT JOIN knowledge.memory_candidates c USING(job_id) LEFT JOIN knowledge.memory_payloads_v2 "
        "p USING(candidate_id) LEFT JOIN knowledge.memory_records m USING(memory_id) "
        "ORDER BY j.created_at,c.ordinal"
    ),
    "reuse-events": (
        "SELECT usage_id,parent_id,memory_id,content_hash,family_id,run_id,request_hash,"
        "call_id,action_id,harness_action_id,stage,outcome,binding FROM knowledge.memory_usage_events ORDER BY usage_id"
    ),
    "promotion-results": (
        "SELECT p.lineage_id,p.source_episode_id,p.support_hash,p.candidate_hash,p.status,p.child_id,"
        "p.validation_receipts->'checks' checks,p.validation_receipts->>'verifier' verifier,"
        "p.validation_receipts->>'evaluation_only' evaluation_only "
        "FROM knowledge.memory_promotion_attempts p ORDER BY p.attempt_id"
    ),
    "fixture-model-calls": (
        "SELECT job_id,profile_hash,model,request_hash,state,reserved_micros,actual_micros,usage,"
        "response_hash FROM knowledge.memory_model_calls ORDER BY created_at"
    ),
}


class Recorder:
    def __init__(self, path):
        path.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.stack = ExitStack()
        self.outputs = {
            name: self.stack.enter_context((path / (name + ".jsonl")).open("x", encoding="utf-8"))
            for name in QUERIES
        }

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        report = (yield).get_result()
        if call.when != "call" or item.path.name not in {
            "test_mi2_admission.py", "test_mi2_service.py",
            "test_mi2_service_promotion.py", "test_mi2_workbench.py",
        }:
            return
        settings = item.funcargs.get("settings")
        if settings is None:
            return
        with connect(settings) as conn:
            database = conn.execute("SELECT current_database() AS name").fetchone()["name"]
            if not re.fullmatch(r"mgar_v3_test_[0-9a-f]{32}", database):
                raise ValueError("Only per-session test databases can be exported")
            for name, query in QUERIES.items():
                for row in conn.execute(query):
                    evidence = {
                        "nodeid": item.nodeid,
                        "mode": "fixture_pg",
                        "pytest": report.outcome,
                        **row,
                    }
                    self.outputs[name].write(
                        json.dumps(evidence, default=str, ensure_ascii=False) + "\n"
                    )
                self.outputs[name].flush()

    def pytest_sessionfinish(self):
        self.stack.close()


def pytest_configure(config):
    config.pluginmanager.register(Recorder(Path(os.environ["MI2_WRITER_EVIDENCE_DIR"])))
