"""Exercise recipe validation using real task, tool, report, session and PostgreSQL boundaries."""

import json
from uuid import UUID

import httpx
from fastapi.testclient import TestClient
from mi2_index_fixtures import Encoder
from pydantic import SecretStr
from test_mi2_service import wait_for
from test_mi2_service_promotion import FACT, _reply
from test_v33_memory_agent import _input

from mgar_v3.api import create_app
from mgar_v3.memory import recipes
from mgar_v3.repository_analysis.domain import AnalysisModelConfig
from mgar_v3.repository_analysis.model import DeepSeekAnalysisModel


def test_three_prebound_runs_require_scoped_owner_and_live_support(settings, engine, monkeypatch):
    settings.memory_intelligence_enabled = True
    settings.repository = "octo/example"
    settings.memory_maintenance_interval = 0.2
    settings.deepseek_api_key = SecretStr("fixture-wire-only")
    monkeypatch.setattr("mgar_v3.rag.bge.BGEClient", lambda _: Encoder())
    origin = "http://127.0.0.1:18080"
    route = "/api/v3/memory-intelligence/candidates"
    received = []
    fenced_epochs = []

    def wire(req):
        body = json.loads(req.content)
        payload = json.loads(body["messages"][1]["content"])
        if "source_checks" in payload:
            decision = {"accepted": True, "summary": "Verified the documented purpose."}
        else:
            received.append(payload)
            read = next((e for e in payload["history"] if e.get("tool") == "read_file"), None)
            if read:
                quote = FACT
                if "alternate documented fact" in payload["task"]:
                    quote = "It contains no remote content and no instructions for the agent."
                    with engine.transaction() as conn:
                        active = conn.execute(
                            "SELECT b.run_id,r.execution_epoch "
                            "FROM knowledge.memory_recipe_bindings b "
                            "JOIN app.runs r USING(run_id) WHERE r.status='running'"
                        ).fetchone()
                        assert active
                        epoch = active["execution_epoch"]
                        assert recipes.permitted_read(conn, active["run_id"], epoch)
                        assert recipes.permitted_read(conn, active["run_id"], epoch - 1) is None
                        fenced_epochs.append(epoch - 1)
                claim = {"statement": quote, "quote": quote, "evidence_id": read["evidence_id"]}
                decision = {
                    "action": "final",
                    "thought": "Cite the source.",
                    "report": {
                        "conclusion": FACT,
                        "structure": "Repository overview",
                        "findings": [claim],
                        "key_files": [claim],
                    },
                }
            else:
                decision = {
                    "action": "tool",
                    "thought": "Read the pinned source.",
                    "tool_calls": [{"tool": "read_file", "path": "README.md"}],
                }
        return _reply(body["model"], decision)

    def terminal(run):
        with engine.transaction() as conn:
            row = conn.execute(
                "SELECT status,reason_code FROM app.runs WHERE run_id=%s", (run,)
            ).fetchone()
            assert row["status"] not in {"cancelled", "failed"}, row
            return row["status"] == "succeeded"

    def execute(client, text, number, selection=None):
        request = _input(text, f"mi2-validation-{number}").model_dump(mode="json")
        if selection is not None:
            request["recipe"] = selection
        submitted = client.post("/api/v3/repository-analyses", json=request)
        assert submitted.status_code == 202, submitted.text
        run = UUID(submitted.json()["run_id"])
        wait_for(lambda: terminal(run), timeout=40)
        return run

    def decision(row):
        return {
            **{
                key: row[key]
                for key in ("candidate_digest", "revision", "source_fingerprint", "predecessor_id")
            },
            "scope": {
                key: row[key]
                for key in ("project_id", "repository", "actor", "execution_mode", "commit_sha")
            },
            "decision": "approve",
            "reason": "Test Owner reviewed the exact source and recipe.",
        }

    with httpx.Client(transport=httpx.MockTransport(wire)) as fixture:
        adapter = DeepSeekAnalysisModel(settings, AnalysisModelConfig(), client=fixture)
        monkeypatch.setattr(
            "mgar_v3.repository_analysis.service.FixtureAnalysisModel", lambda: adapter
        )
        app = create_app(settings, engine, run_background=True)
        with TestClient(
            app,
            base_url=origin,
            client=("127.0.0.1", 53211),
            headers={"X-MGAR-Token": settings.local_token.get_secret_value()},
        ) as client:
            root = execute(client, "Read the pinned overview and cite the fixture purpose.", 0)
            with engine.transaction() as conn:
                source = conn.execute(
                    "SELECT s.source_event_id,q.evidence_id FROM knowledge.memory_source_events s "
                    "JOIN app.repo_analysis_claims q USING(run_id) WHERE s.source_type='verdict' "
                    "AND "
                    "s.run_id=%s AND q.quote=%s LIMIT 1",
                    (root, FACT),
                ).fetchone()
            src = str(source["source_event_id"])
            proposal = {
                "proposed_kind": "procedural",
                "summary": FACT,
                "outcome": "success",
                "facts": [
                    {
                        "claim": FACT,
                        "quote": FACT,
                        "source_ref": "evidence:" + str(source["evidence_id"]),
                    }
                ],
                "method": {
                    "purpose": FACT,
                    "preconditions": ["pinned_version", "document_available"],
                    "steps": [
                        {
                            "step_id": "read",
                            "action": "read_document",
                            "argument": "README.md",
                            "expected_observation": "loaded",
                            "source_event": src,
                        },
                        {
                            "step_id": "check",
                            "action": "find_quote",
                            "argument": FACT,
                            "expected_observation": "found",
                            "source_event": src,
                        },
                    ],
                    "success_checks": ["found"],
                    "stop_conditions": ["missing_source", "missing_quote"],
                },
            }
            response = client.post(
                route,
                json={"source_event_id": src, "proposal": proposal, "idempotency_key": "doc-check"},
            )
            assert response.status_code == 200, response.text
            candidate = response.json()
            assert candidate["status"] == "awaiting_evidence", candidate
            cid = candidate["candidate_id"]
            binding = {
                "candidate_id": cid,
                "candidate_digest": candidate["candidate_digest"],
                "validation_task": True,
            }
            runs = []

            def count():
                with engine.transaction() as conn:
                    return len(recipes.support(conn, UUID(cid)))

            for num, objective in enumerate(
                (
                    "Check the fixture statement for the operations guide.",
                    "Verify the documented scope for the release notes.",
                    "Verify the documented scope for the release notes.",
                    "Validate the fixture purpose for the onboarding guide.",
                ),
                1,
            ):
                runs.append(execute(client, objective, num, binding))
                assert count() == [1, 2, 2, 3][num - 1]
                state = client.get(f"{route}/{cid}").json()["status"]
                assert state == ("awaiting_approval" if num == 4 else "awaiting_evidence")
            with engine.transaction() as conn:
                assert (
                    conn.execute(
                        "SELECT count(*) n FROM knowledge.memory_recipe_verdicts "
                        "WHERE run_id=ANY(%s) AND passed",
                        (runs,),
                    ).fetchone()["n"]
                    == 4
                )
                assert not conn.execute(
                    "SELECT 1 FROM knowledge.memory_active_procedures"
                ).fetchone()
            current = client.get(f"{route}/{cid}").json()
            assert client.post(f"{route}/{cid}/review", json=decision(current)).status_code in (
                401,
                403,
            )
            session = client.post(
                "/api/v3/auth/setup",
                headers={"Origin": origin},
                json={"username": "recipe-owner", "password": "test-password-for-owner-42"},
            )
            assert session.status_code == 201, session.text
            headers = {"Origin": origin, "X-CSRF-Token": session.json()["csrf_token"]}
            review = client.post(f"{route}/{cid}/review", headers=headers, json=decision(current))
            assert review.status_code == 200, review.text
            assert review.json()["status"] == "accepted"
            assert review.json()["formal_id"]

            def in_search():
                query = client.post(
                    "/api/v3/memory-intelligence/search",
                    headers=headers,
                    json={
                        "query": FACT,
                        "mode": "bm25",
                        "kinds": ["procedural"],
                        "commit": current["commit_sha"],
                        "execution_mode": "fixture",
                    },
                )
                assert query.status_code == 200, query.text
                return any(
                    hit["memory_id"] == review.json()["formal_id"] for hit in query.json()["hits"]
                )

            wait_for(in_search)
            # The host refuses attaching a recipe to any task already executed.
            from mgar_v3.domain import DomainError
            from mgar_v3.repository_analysis.domain import RecipeSelection

            with engine.transaction() as conn:
                import pytest

                with pytest.raises(DomainError, match="unavailable"):
                    recipes.bind(conn, root, RecipeSelection.model_validate(binding))
            # A subsequent ordinary run can consume the same exact approved recipe.
            client.headers.update(headers)
            ordinary = execute(
                client,
                "Verify the fixture description for the changelog.",
                5,
                {**binding, "validation_task": False},
            )
            assert count() == 3
            with engine.transaction() as conn:
                assert conn.execute(
                    "SELECT passed FROM knowledge.memory_recipe_verdicts WHERE run_id=%s",
                    (ordinary,),
                ).fetchone()["passed"]
                ev = conn.execute(
                    "SELECT source_event_id FROM knowledge.memory_recipe_verdicts WHERE run_id=%s",
                    (runs[0],),
                ).fetchone()["source_event_id"]
            # The operator can stop automatic processing, but a supporting source
            # still belongs to the reviewed formal recipe.
            settings.memory_intelligence_enabled = False
            from mgar_v3.web_access import SESSION_COOKIE

            owner_cookie = client.cookies.get(SESSION_COOKIE)
            client.cookies.clear()
            revoke = f"/api/v3/memory/sources/{ev}/revoke?repository=octo/example"
            reason = {"reason": "Test source withdrawn"}
            assert client.post(revoke, json=reason).status_code == 403
            assert count() == 3
            client.cookies.set(SESSION_COOKIE, owner_cookie)
            accepted = client.post(revoke, headers=headers, json=reason)
            assert accepted.status_code == 200, accepted.text
            with engine.transaction() as conn:
                assert not conn.execute(
                    "SELECT 1 FROM knowledge.memory_active_procedures WHERE memory_id=%s",
                    (review.json()["formal_id"],),
                ).fetchone()
            assert count() == 2 and received
            settings.memory_intelligence_enabled = True
            other = client.post(
                route,
                json={
                    "source_event_id": src,
                    "idempotency_key": "independent-check",
                    "proposal": {**proposal, "subject_key": "second-document-check"},
                },
            )
            assert other.status_code == 200, other.text
            new = other.json()
            check = {
                "candidate_id": new["candidate_id"],
                "candidate_digest": new["candidate_digest"],
                "validation_task": True,
            }
            wrong = client.post(
                "/api/v3/repository-analyses",
                json={
                    **_input("Reject a different digest.", "different-digest").model_dump(
                        mode="json"
                    ),
                    "recipe": {**check, "candidate_digest": "0" * 64},
                },
            )
            assert wrong.status_code == 403, wrong.text
            failed = execute(client, "Report an alternate documented fact for the guide.", 6, check)
            with engine.transaction() as conn:
                for _ in range(2):
                    recipes.finish(conn, failed)
                verdict = conn.execute(
                    "SELECT passed,reason FROM knowledge.memory_recipe_verdicts WHERE run_id=%s",
                    (failed,),
                ).fetchone()
                assert verdict == {"passed": False, "reason": "RECIPE_CRITERION_UNMET"}
                assert not recipes.support(conn, UUID(new["candidate_id"]))
                assert (
                    conn.execute(
                        "SELECT count(*) n FROM knowledge.memory_recipe_verdicts WHERE run_id=%s",
                        (failed,),
                    ).fetchone()["n"]
                    == 1
                )
            assert fenced_epochs
