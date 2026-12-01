"""Controlled SA22 export repair against the locally built, pinned Docker image."""

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from mgar_v3.domain import digest
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.harness.broker import IsolatedExecutionBroker
from mgar_v3.harness.public_probe_types import (
    PUBLIC_PROBE_PREFIX,
    PublicProbeFrame,
    PublicProbePlan,
)
from mgar_v3.harness.regression_inputs import test_hashes as existing_test_hashes
from mgar_v3.harness.regression_types import IndependentRegressionReport, IndependentTestReceipt
from mgar_v3.harness.workspace import _scan, _tree_hash

V3 = Path(__file__).resolve().parents[1]
FIXTURE = V3 / "examples/sa22-export"
IMAGE_LOCK = V3 / ".local/r03/sandbox-lock.json"
PROBE = PublicProbePlan(
    plan_id="export-last-row",
    asset_sha256="21e3acacb618e1bf4c0d54c0bd7c898472004373dfae9a7bb9c193d481ef4dae",
    case_ids=("last-row",),
)


def tree(source):
    return _tree_hash(_scan(source)[0])


def make_candidates(root):
    baseline = root / "baseline"
    (baseline / "tests").mkdir(parents=True)
    shutil.copy(FIXTURE / "export_rows.py", baseline)
    shutil.copy(FIXTURE / "existing_suite.py", baseline / "tests/test_export.py")
    final = root / "final"
    shutil.copytree(baseline, final)
    source = final / "export_rows.py"
    source.write_text(source.read_text().replace("writerows(rows[:-1])", "writerows(rows)"))
    return baseline, final


def test_frozen_probe_distinguishes_the_known_defect_from_an_execution_error(tmp_path):
    baseline, final = make_candidates(tmp_path)
    broken = tmp_path / "missing-program"
    broken.mkdir()
    cases = ((baseline, "assertion_failed"), (final, "passed"), (broken, "error"))
    for candidate, outcome in cases:
        # This fixture-only smoke test runs just the repository's known sample files.
        result = subprocess.run(
            [sys.executable, "-I", "-B", FIXTURE / "probe.py"],
            cwd=candidate,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.stdout.startswith(PUBLIC_PROBE_PREFIX) and not result.stderr
        frame = PublicProbeFrame.model_validate_json(
            result.stdout.removeprefix(PUBLIC_PROBE_PREFIX)
        )
        assert frame.asset_sha256 == PROBE.asset_sha256 and frame.plan_id == PROBE.plan_id
        assert [(case.id, case.status) for case in frame.cases] == [("last-row", outcome)]
        assert result.returncode == (0 if outcome == "passed" else 1)


@pytest.mark.skipif(
    not IMAGE_LOCK.is_file(), reason="build the pinned R03 image with make sandbox-build"
)
def test_export_patch_is_verified_only_for_its_own_ticket_run_and_tree(tmp_path, monkeypatch):
    from mgar_v3.harness.repair_verification import RepairVerificationRequest, assess, verify

    baseline, final = make_candidates(tmp_path)
    # A file in the candidate may share a stdlib name. The frozen suite must
    # still use the image's unittest runner and execute the original test.
    (final / "unittest.py").write_text("raise RuntimeError('candidate loaded as unittest')\n")
    # Give the artificial project a real base revision for the handoff.
    subprocess.run(["git", "init", "-q", baseline], check=True)
    subprocess.run(["git", "-C", baseline, "add", "."], check=True)
    subprocess.run(
        [
            "git", "-C", baseline, "-c", "user.name=Owner", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "Freeze export baseline",
        ],
        check=True,
    )
    probe_root = tmp_path / "registry"
    target = probe_root / PROBE.asset_sha256 / "probe.py"
    target.parent.mkdir(parents=True)
    shutil.copy(FIXTURE / "probe.py", target)
    target.chmod(0o444)
    assert hashlib.sha256(target.read_bytes()).hexdigest() == PROBE.asset_sha256
    request = RepairVerificationRequest(
        schema_version="sa22-harness-repair-v1",
        ticket_id=uuid4(),
        coding_id=uuid4(),
        run_id=uuid4(),
        execution_epoch=1,
        repository="fixture/sa22-export",
        base_commit=subprocess.check_output(
            ["git", "-C", baseline, "rev-parse", "HEAD"], text=True
        ).strip(),
        super_agent_commit="d98c2f2f9d3974d1bab3515c5c8dc7e9d0fd6ee5",
        harness_commit=subprocess.check_output(
            ["git", "-C", V3, "rev-parse", "HEAD"], text=True
        ).strip(),
        baseline_tree=tree(baseline),
        final_tree=tree(final),
        image_id=json.loads(IMAGE_LOCK.read_text())["image_id"],
        existing_tests_hash=digest(existing_test_hashes(baseline)),
        probe=PROBE,
        expected_failure_id="last-row",
    )
    evidence = tmp_path / "evidence"
    artifacts = ArtifactStore(evidence / "artifacts")
    assert assess(request, artifacts).status == "incomplete"
    execution = dict(
        baseline=baseline,
        final=final,
        probe_root=probe_root,
        image_lock=IMAGE_LOCK,
        evidence=evidence,
    )
    verified = verify(request, **execution)
    assert verified.status == "verified", verified
    refs = dict(baseline_ref=verified.baseline_ref, final_ref=verified.final_ref)
    assert assess(request, artifacts, **refs) == verified
    assert request.final_tree == tree(final) and request.baseline_tree == tree(baseline)

    for phase, ref in (("baseline", verified.baseline_ref), ("final", verified.final_ref)):
        report = IndependentRegressionReport.model_validate_json(artifacts.read(ref))
        assert report.phase == phase and report.image_id == request.image_id
        receipts = [
            IndependentTestReceipt.model_validate_json(artifacts.read(ref))
            for ref in report.receipt_refs
        ]
        assert len(receipts) == 2
        probe = next(receipt for receipt in receipts if receipt.argv == PROBE.argv)
        suite = next(receipt for receipt in receipts if receipt.argv != PROBE.argv)
        assert probe.exit_code == (1 if phase == "baseline" else 0)
        assert probe.result.cases[0].outcome == ("failed" if phase == "baseline" else "passed")
        assert suite.exit_code == 0 and suite.result.tests_run == 1
        for receipt in receipts:
            assert receipt.log_complete and not receipt.log_truncated
            assert len(artifacts.read(receipt.log_hash)) == receipt.log_bytes > 0

    def forbid_relaunch(*args, **kwargs):
        pytest.fail("Completed independent evidence should have been reused")

    monkeypatch.setattr(IsolatedExecutionBroker, "launch", forbid_relaunch)
    assert verify(request, **execution) == verified
    export = final / "export_rows.py"
    export.write_text("# another revision\n" + export.read_text())
    for change in ({"final_tree": tree(final)}, {"ticket_id": uuid4()}, {"run_id": uuid4()}):
        assert assess(request.model_copy(update=change), artifacts, **refs).status != "verified"
