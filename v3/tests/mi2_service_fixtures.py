"""Controlled extraction for service tests using a real job ledger and indexing lifecycle."""

import json
import re
import textwrap

from mi2_index_fixtures import Encoder

from mgar_v3.memory import extraction, jobs


def install_model_fixtures(monkeypatch, settings):
    encoder = Encoder()
    monkeypatch.setattr("mgar_v3.rag.bge.BGEClient", lambda _: encoder)

    def fixture_profile(scoped):
        return extraction.ModelProfile(
            purpose="magr-memory-intelligence-v2",
            project_id=scoped.project_id,
            repository=scoped.repository,
            actor=scoped.local_actor,
            model_id="fixture:service",
            price_version="fixture-v1",
            max_calls=40,
            max_cost_micros=100000,
            input_micros_per_million=1,
            output_micros_per_million=1,
            max_input_bytes=60000,
            max_output_tokens=1024,
        )

    monkeypatch.setattr(extraction, "authorize", fixture_profile)

    def send(_settings, request):
        env = json.loads(request["messages"][1]["content"])
        report = env["fields"]["report"]
        quoted = re.search(r"    ```text\n(.*?)\n    ```", report, flags=re.DOTALL)
        fact = textwrap.dedent(quoted[1]) if quoted else report.splitlines()[0]
        ref = next(
            (
                key
                for key, text in env["fields"].items()
                if key.startswith("evidence:") and fact in text
            ),
            "report",
        )
        candidate = {
            "proposed_kind": "episodic",
            "summary": fact,
            "outcome": env["outcome"],
            "facts": [{"claim": fact, "quote": fact, "source_ref": ref}],
        }
        return extraction.Reply(
            content=json.dumps(
                {
                    "schema_version": "memory-extraction-v2",
                    "source_event_hash": env["source_event_hash"],
                    "candidates": [candidate],
                }
            ),
            model_id="fixture:service",
            provider_id="controlled",
            input_tokens=50,
            output_tokens=40,
        )

    def tick(scoped):
        return jobs.process_one(scoped, send=send)

    monkeypatch.setattr("mgar_v3.memory.consumer.process_one", tick)
    return tick
