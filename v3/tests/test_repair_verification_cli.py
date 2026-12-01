"""Exercise the independent repair commands through the normal mgar entry point."""

import json
from uuid import uuid4

import pytest
from test_repair_verification import EXPECTED, OTHER, UNIT_FAIL, report

from mgar_v3.cli import main
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.harness import headless
from mgar_v3.harness.repair_verification import RepairVerificationRequest


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    def no_api(*args, **kwargs):
        pytest.fail("Local repair verification opened the service client")

    monkeypatch.setattr(headless, "HarnessClient", no_api)
    payload = {
        "schema_version": "sa22-harness-repair-v1",
        "repository": "example/exporter",
        "ticket_id": str(uuid4()), "coding_id": str(uuid4()), "run_id": str(uuid4()),
        "execution_epoch": 1,
        "base_commit": "a" * 40, "super_agent_commit": "b" * 40, "harness_commit": "c" * 40,
        "baseline_tree": "d" * 64, "final_tree": "e" * 64,
        "image_id": "sha256:" + "f" * 64, "existing_tests_hash": "1" * 64,
        "probe": {"plan_id": "export", "asset_sha256": "2" * 64, "case_ids": [EXPECTED, OTHER]},
        "expected_failure_id": EXPECTED,
    }
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(payload))
    evidence = tmp_path / "evidence"
    return request_path, evidence, ["--request", str(request_path), "--evidence", str(evidence)]


def register_report(directory, phase, reference, artifacts):
    marker = directory / phase / "report-ref.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    receipt = json.loads(artifacts.read(reference))["receipt_id"]
    marker.write_text(json.dumps({"artifact_hash": reference, "receipt_id": receipt}))
    return marker


def test_check_repair_prints_verdict_and_exit_code_for_each_evidence_state(handoff, capsys):
    request_path, evidence, flags = handoff
    request = RepairVerificationRequest.model_validate_json(request_path.read_bytes())
    artifacts = ArtifactStore(evidence / "artifacts")
    baseline = report(request, artifacts, "baseline")
    directory = evidence / "requests" / request.request_sha256
    register_report(directory, "baseline", baseline, artifacts)
    for final, expected_exit, status in [
        (report(request, artifacts, "final"), 0, "verified"),
        (report(request, artifacts, "final", existing=(UNIT_FAIL, 1, "failed")), 1, "failed"),
    ]:
        register_report(directory, "final", final, artifacts)
        refs = ["--baseline-ref", baseline, "--final-ref", final]
        assert main(["harness", "check-repair", *flags, *refs]) == expected_exit
        output = capsys.readouterr()
        assert json.loads(output.out)["status"] == status
        assert not output.err
    assert main(["harness", "check-repair", *flags]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "incomplete"


@pytest.mark.parametrize(
    "bad_registration", [None, "{", "[]", json.dumps({"artifact_hash": "0" * 64})]
)
def test_valid_cas_evidence_needs_the_registered_reference(handoff, capsys, bad_registration):
    request_path, evidence, flags = handoff
    request = RepairVerificationRequest.model_validate_json(request_path.read_bytes())
    artifacts = ArtifactStore(evidence / "artifacts")
    directory = evidence / "requests" / request.request_sha256
    baseline = report(request, artifacts, "baseline")
    final = report(request, artifacts, "final")
    register_report(directory, "baseline", baseline, artifacts)
    if bad_registration is not None:
        marker = directory / "final" / "report-ref.json"
        marker.parent.mkdir()
        marker.write_text(bad_registration)
    assert main(["harness", "check-repair", *flags, "--baseline-ref", baseline,
                 "--final-ref", final]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "incomplete" and result["final_ref"] is None
    assert any(check["requirement_id"] == "final" and check["status"] == "missing"
               and "registered reference" in check["detail"] for check in result["checks"])


def test_repair_cli_distinguishes_configuration_and_request_errors(handoff, capsys):
    request_path, _, flags = handoff
    missing = str(request_path.parent / "missing")
    assert main(["harness", "verify-repair", *flags, "--baseline", missing, "--final", missing,
                 "--probe-root", missing, "--image-lock", missing]) == 3
    assert json.loads(capsys.readouterr().err)["code"] == "REPAIR_CONFIGURATION_ERROR"
    request_path.write_text("{")
    assert main(["harness", "check-repair", *flags]) == 3
    output = capsys.readouterr()
    assert not output.out and json.loads(output.err)["code"] == "REPAIR_INPUT_INVALID"
