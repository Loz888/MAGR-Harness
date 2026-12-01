"""Exercise the SA22 evidence boundary using controlled logs in a real artifact store."""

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
from mgar_v3.harness.public_probe_types import PUBLIC_PROBE_PREFIX, PublicProbePlan
from mgar_v3.harness.regression_inputs import test_hashes as existing_test_hashes
from mgar_v3.harness.regression_types import (
    IndependentRegressionReport,
    IndependentTestReceipt,
    seal,
)
from mgar_v3.harness.repair_verification import RepairVerificationRequest, assess, verify
from mgar_v3.harness.test_results import parse_independent_test
from mgar_v3.harness.workspace import _scan, _tree_hash

EXPECTED = "export.last-row"
OTHER = "export.first-row"
EXISTING = "test_headers (test_export.Exporter.test_headers)"
UNIT_PASS = f"{EXISTING} ... ok\n\nRan 1 test in 0.001s\n\nOK\n"
UNIT_FAIL = f"{EXISTING} ... FAIL\n\nRan 1 test in 0.001s\n\nFAILED (failures=1)\n"


@pytest.fixture
def candidate():
    return RepairVerificationRequest(
        schema_version="sa22-harness-repair-v1",
        ticket_id=uuid4(),
        coding_id=uuid4(),
        run_id=uuid4(),
        execution_epoch=3,
        repository="example/exporter",
        base_commit="a" * 40,
        super_agent_commit="b" * 40,
        harness_commit="c" * 40,
        baseline_tree="d" * 64,
        final_tree="e" * 64,
        image_id="sha256:" + "f" * 64,
        existing_tests_hash=digest({"tests/test_export.py": "1" * 64}),
        probe=PublicProbePlan(
            plan_id="export-behavior",
            asset_sha256="2" * 64,
            case_ids=(EXPECTED, OTHER),
        ),
        expected_failure_id=EXPECTED,
    )


@pytest.fixture
def cas(tmp_path):
    return ArtifactStore(tmp_path / "artifacts")


def probe_log(probe, outcomes, **changes):
    frame = dict(
        plan_id=probe.plan_id,
        asset_sha256=probe.asset_sha256,
        cases=[
            {"id": name, "status": state}
            for name, state in zip(probe.case_ids, outcomes, strict=True)
        ],
    )
    frame.update(changes)
    return PUBLIC_PROBE_PREFIX + json.dumps(frame) + "\n"


def report(candidate, cas, phase, *, target=None, existing=None, **bindings):
    """Store two independently parsed command receipts, their logs, and their manifest."""
    final = phase == "final"
    scope = dict(
        task_id=str(candidate.coding_id),
        experiment_id=candidate.request_sha256,
        execution_task_id=str(candidate.coding_id) if final else None,
        run_id=str(candidate.run_id) if final else None,
        execution_epoch=candidate.execution_epoch if final else None,
        phase=phase,
        role="public_regression",
        plan_hash=candidate.plan.plan_hash,
        tree_hash=candidate.final_tree if final else candidate.baseline_tree,
        public_tests_hash=candidate.existing_tests_hash,
        environment_spec_hash="3" * 64,
        image_id=candidate.image_id,
    )
    scope.update(bindings)
    if target is None:
        status = "passed" if final else "assertion_failed"
        target = (
            probe_log(candidate.probe, (status, "passed")),
            0 if final else 1,
            "exited" if final else "failed",
        )
    if existing is None:
        existing = (UNIT_PASS, 0, "exited")
    receipts = []
    for cmd, (output, exit_code, state) in zip(
        candidate.plan.commands,
        (target, existing),
        strict=True,
    ):
        complete = state in {"exited", "failed"}
        raw = output.encode()
        receipt = seal(
            IndependentTestReceipt,
            dict(
                **scope,
                suite_id=cmd.suite_id,
                verifier_tree_before=scope["tree_hash"],
                verifier_tree_after=scope["tree_hash"],
                public_argv=cmd.public_argv,
                argv=cmd.argv,
                cwd=cmd.cwd,
                environment_hash="4" * 64,
                command_id=f"{phase}-{cmd.suite_id}",
                handle_id=f"handle-{phase}-{cmd.suite_id}",
                state=state,
                exit_code=exit_code,
                started_at="2026-12-01T00:00:00Z",
                finished_at="2026-12-01T00:00:01Z",
                log_hash=cas.put(raw),
                log_bytes=len(raw),
                log_complete=complete,
                log_truncated=False,
                result=parse_independent_test(cmd, output, exit_code, complete=complete),
            ),
        )
        receipts.append(receipt)
    if any(not item.result.complete for item in receipts):
        status = "BLOCKED"
    elif any(item.result.status == "FAIL" for item in receipts):
        status = "FAIL"
    else:
        status = "PASS"
    manifest = seal(
        IndependentRegressionReport,
        dict(
            **scope,
            status=status,
            observed_tree_before=scope["tree_hash"],
            observed_tree_after=scope["tree_hash"],
            suite_ids=[item.suite_id for item in receipts],
            receipt_refs=[cas.put(item.model_dump_json().encode()) for item in receipts],
            detail="Controlled evidence fixture",
        ),
    )
    return cas.put(manifest.model_dump_json().encode())


def test_worker_self_checks_leave_both_independent_phases_outstanding(candidate, cas):
    result = assess(candidate, cas)
    assert result.status == "incomplete"
    assert result.baseline_ref is None and result.final_ref is None
    assert result.checks


def test_verified_repair_binds_both_reports_and_request(candidate, cas):
    baseline = report(candidate, cas, "baseline")
    final = report(candidate, cas, "final")
    result = assess(candidate, cas, baseline_ref=baseline, final_ref=final)
    assert result.status == "verified"
    assert result.request_sha256 == candidate.request_sha256
    assert (result.baseline_ref, result.final_ref) == (baseline, final)


@pytest.mark.parametrize(
    "outcomes,code,state,frame_changes",
    [
        (("passed", "passed"), 0, "exited", {}),
        (("passed", "assertion_failed"), 1, "failed", {}),
        (("assertion_failed", "assertion_failed"), 1, "failed", {}),
        (("error", "passed"), 1, "failed", {}),
        (("skipped", "passed"), 0, "exited", {}),
        (("assertion_failed", "passed"), 2, "failed", {}),
        (("assertion_failed", "passed"), 1, "timed_out", {}),
        (("assertion_failed", "passed"), 1, "failed", {"plan_id": "other-probe"}),
        (("assertion_failed", "passed"), 1, "failed", {"asset_sha256": "8" * 64}),
    ],
    ids=[
        "already-green",
        "wrong-failure",
        "extra-failure",
        "error",
        "skip",
        "bad-exit",
        "timed-out",
        "wrong-probe-id",
        "wrong-probe-bytes",
    ],
)
def test_baseline_requires_exact_red(candidate, cas, outcomes, code, state, frame_changes):
    raw = probe_log(candidate.probe, outcomes, **frame_changes)
    baseline = report(candidate, cas, "baseline", target=(raw, code, state))
    final = report(candidate, cas, "final")
    assert assess(candidate, cas, baseline_ref=baseline, final_ref=final).status != "verified"


@pytest.mark.parametrize("suite", ["target", "existing"])
def test_complete_final_assertion_failure_is_a_failed_candidate(candidate, cas, suite):
    if suite == "target":
        observed = (probe_log(candidate.probe, ("assertion_failed", "passed")), 1, "failed")
    else:
        observed = (UNIT_FAIL, 1, "failed")
    baseline = report(candidate, cas, "baseline")
    final = report(candidate, cas, "final", **{suite: observed})
    assert assess(candidate, cas, baseline_ref=baseline, final_ref=final).status == "failed"


def test_no_existing_tests_discovered_cannot_verify(candidate, cas):
    baseline = report(candidate, cas, "baseline")
    final = report(candidate, cas, "final", existing=("Ran 0 tests in 0.000s\n\nOK\n", 0, "exited"))
    assert assess(candidate, cas, baseline_ref=baseline, final_ref=final).status == "incomplete"


@pytest.mark.parametrize(
    "field,value",
    [
        ("final_tree", "7" * 64),
        ("ticket_id", uuid4()),
        ("run_id", uuid4()),
        ("repository", "example/other"),
        ("super_agent_commit", "3" * 40),
        ("harness_commit", "4" * 40),
        ("base_commit", "5" * 40),
    ],
)
def test_manifest_reuse_on_another_request_is_incomplete(candidate, cas, field, value):
    baseline = report(candidate, cas, "baseline")
    final = report(candidate, cas, "final")
    other = candidate.model_copy(update={field: value})
    assert other.request_sha256 != candidate.request_sha256
    assert assess(other, cas, baseline_ref=baseline, final_ref=final).status == "incomplete"


@pytest.mark.parametrize(
    "binding,value",
    [
        ("execution_epoch", 2),
        ("tree_hash", "8" * 64),
        ("image_id", "sha256:" + "8" * 64),
        ("public_tests_hash", "8" * 64),
        ("environment_spec_hash", "8" * 64),
    ],
)
def test_final_receipts_require_current_run_and_frozen_inputs(candidate, cas, binding, value):
    baseline = report(candidate, cas, "baseline")
    final = report(candidate, cas, "final", **{binding: value})
    assert assess(candidate, cas, baseline_ref=baseline, final_ref=final).status == "incomplete"


@pytest.mark.parametrize("item", ["manifest", "receipt", "log"])
@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_raw_evidence_is_reopened_and_verified(candidate, cas, item, damage):
    baseline = report(candidate, cas, "baseline")
    final = report(candidate, cas, "final")
    manifest = IndependentRegressionReport.model_validate_json(cas.read(final))
    receipt_ref = manifest.receipt_refs[0]
    receipt = IndependentTestReceipt.model_validate_json(cas.read(receipt_ref))
    path = cas.path({"manifest": final, "receipt": receipt_ref, "log": receipt.log_hash}[item])
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"different bytes")
    assert assess(candidate, cas, baseline_ref=baseline, final_ref=final).status == "incomplete"


def test_discovery_must_cover_original_existing_cases(candidate, cas):
    baseline = report(candidate, cas, "baseline")
    changed_discovery = UNIT_PASS.replace(EXISTING, "test_other (test_api.Other.test_other)")
    final = report(candidate, cas, "final", existing=(changed_discovery, 0, "exited"))
    assert assess(candidate, cas, baseline_ref=baseline, final_ref=final).status != "verified"


def test_saved_pass_counters_are_reparsed_against_raw_logs(candidate, cas):
    baseline = report(candidate, cas, "baseline")
    final = report(candidate, cas, "final")
    manifest = IndependentRegressionReport.model_validate_json(cas.read(final))
    receipt = IndependentTestReceipt.model_validate_json(cas.read(manifest.receipt_refs[0]))
    # Both changed artifacts have valid content addresses and seals. Only the
    # raw observation disagrees with the receipt's claimed passing counters.
    red_bytes = probe_log(candidate.probe, ("assertion_failed", "passed")).encode()
    fields = receipt.model_dump(exclude={"receipt_id"})
    fields.update(
        log_hash=cas.put(red_bytes), log_bytes=len(red_bytes), exit_code=1, state="failed"
    )
    red_receipt = seal(IndependentTestReceipt, fields)
    manifest_fields = manifest.model_dump(exclude={"receipt_id"})
    manifest_fields["receipt_refs"] = (
        cas.put(red_receipt.model_dump_json().encode()),
        manifest.receipt_refs[1],
    )
    inconsistent_manifest = seal(IndependentRegressionReport, manifest_fields)
    inconsistent = cas.put(inconsistent_manifest.model_dump_json().encode())
    assert (
        assess(candidate, cas, baseline_ref=baseline, final_ref=inconsistent).status == "incomplete"
    )


def test_export_candidate_can_pass_worker_self_check_and_still_drop_last_row(
    candidate, cas, tmp_path
):
    sample = Path(__file__).resolve().parents[1] / "examples/sa22-export"
    baseline = tmp_path / "baseline"
    (baseline / "tests").mkdir(parents=True)
    shutil.copyfile(sample / "export_rows.py", baseline / "export_rows.py")
    shutil.copyfile(sample / "existing_suite.py", baseline / "tests/test_export.py")
    final = tmp_path / "worker-candidate"
    shutil.copytree(baseline, final)
    source = final / "export_rows.py"
    source.write_text(source.read_text().replace("rows[:-1]", "rows[:1]"))
    request = candidate.model_copy(
        update={
            "repository": "fixture/sa22-export",
            "baseline_tree": _tree_hash(_scan(baseline)[0]),
            "final_tree": _tree_hash(_scan(final)[0]),
            "existing_tests_hash": digest(existing_test_hashes(baseline)),
            "probe": PublicProbePlan(
                plan_id="export-last-row",
                asset_sha256=hashlib.sha256((sample / "probe.py").read_bytes()).hexdigest(),
                case_ids=("last-row",),
            ),
            "expected_failure_id": "last-row",
        }
    )
    assert request.baseline_tree != request.final_tree
    worker = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=final,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert b"test_empty_export_includes_header" in worker.stderr and b"OK" in worker.stderr
    exported = subprocess.run(
        [sys.executable, "-I", "-B", source],
        input=b'[["alpha"], ["omega"]]',
        cwd=final,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert exported.stdout == b"name\nalpha\n"

    # Even if passed along with the task's correct identifiers, the actual
    # self-check transcript has no verifier manifest or independent receipts.
    worker_ref = cas.put(
        json.dumps(
            {
                "producer": "worker",
                "request_sha256": request.request_sha256,
                "status": "passed",
                "exit_code": worker.returncode,
                "log": worker.stderr.decode(),
            }
        ).encode()
    )
    for final_ref in (None, worker_ref):
        result = assess(request, cas, final_ref=final_ref)
        assert result.status == "incomplete"
        assert {check.requirement_id for check in result.checks if check.status == "missing"} == {
            "baseline",
            "final",
        }


@pytest.mark.parametrize("bound", [True, False], ids=["matching-task", "different-task"])
def test_partial_manifest_only_propagates_bound_runner_detail(candidate, cas, bound):
    actual = report(candidate, cas, "final")
    manifest = IndependentRegressionReport.model_validate_json(cas.read(actual))
    reason = "Independent execution was dispatched without a verified final receipt"
    fields = manifest.model_dump(exclude={"receipt_id"})
    fields.update(receipt_refs=(), status="BLOCKED", detail=reason)
    if not bound:
        fields["run_id"] = str(uuid4())
    partial = seal(IndependentRegressionReport, fields)
    result = assess(candidate, cas, final_ref=cas.put(partial.model_dump_json().encode()))
    assert result.status == "incomplete"
    missing = next(check for check in result.checks if check.requirement_id == "final")
    assert missing.status == "missing"
    assert (reason in missing.detail) == bound


@pytest.mark.parametrize("malformed", ["{", "null", '{"scripts":[]}'])
def test_unreadable_baseline_test_freeze_leaves_verification_incomplete(
    candidate, tmp_path, malformed
):
    baseline, final, probe_root = (tmp_path / name for name in ("baseline", "final", "registry"))
    for path in (baseline, final, probe_root):
        path.mkdir()
    (baseline / "package.json").write_text(malformed)
    lock = tmp_path / "image.json"
    lock.write_text(json.dumps({"image_id": candidate.image_id}))
    result = verify(
        candidate,
        baseline=baseline,
        final=final,
        image_lock=lock,
        probe_root=probe_root,
        evidence=tmp_path / "evidence",
    )
    assert result.status == "incomplete"
    assert result.baseline_ref is None and result.final_ref is None
    assert [check.requirement_id for check in result.checks] == ["existing-regression"]
