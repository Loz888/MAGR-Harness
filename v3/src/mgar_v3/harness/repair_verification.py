"""SA22's controller-to-controller handoff for an independently tested Python repair."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, ValidationError, model_validator

from mgar_v3.domain import DomainError, Model, digest
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.harness.contracts import VerificationCheck
from mgar_v3.harness.independent_runner import IndependentRegressionRunner, load_report
from mgar_v3.harness.public_probe_types import PublicProbePlan
from mgar_v3.harness.regression_inputs import test_hashes
from mgar_v3.harness.regression_types import (
    SHA,
    IndependentRegressionReport,
    IndependentTestReceipt,
    RegressionCommand,
    RegressionPlan,
)
from mgar_v3.harness.workspace import _scan, _tree_hash

Hash = Annotated[str, Field(pattern=SHA)]
Commit = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
Phase = Literal["baseline", "final"]
# Load the stdlib runner before adding the candidate to its import path.
_EXISTING = (
    "python3",
    "-I",
    "-B",
    "-c",
    "import sys, unittest; sys.path.append('/workspace'); unittest.main(module=None)",
    "discover",
    "-s",
    "tests",
    "-v",
)


class RepairVerificationRequest(Model):
    """A trusted Engine seal plus the operator's pre-Worker freeze. No host paths."""

    schema_version: Literal["sa22-harness-repair-v1"]
    ticket_id: UUID
    coding_id: UUID
    run_id: UUID
    execution_epoch: int = Field(ge=1, strict=True)
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=250)
    base_commit: Commit
    super_agent_commit: Commit
    harness_commit: Commit
    baseline_tree: Hash
    final_tree: Hash
    existing_tests_hash: Hash
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    probe: PublicProbePlan
    expected_failure_id: str

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if self.expected_failure_id not in self.probe.case_ids:
            raise ValueError("The expected baseline assertion must be in the frozen probe")
        return self

    @property
    def request_sha256(self) -> str:
        return digest(self.model_dump(mode="json"))

    @property
    def plan(self) -> RegressionPlan:
        return RegressionPlan(
            commands=(
                RegressionCommand(
                    suite_id="target-behavior",
                    framework="public-probe",
                    public_argv=self.probe.argv,
                    argv=self.probe.argv,
                    public_probe=self.probe,
                ),
                RegressionCommand(
                    suite_id="existing-regression",
                    framework="unittest",
                    public_argv=_EXISTING,
                    argv=_EXISTING,
                ),
            )
        )


class RepairVerificationResult(Model):
    schema_version: Literal["sa22-harness-repair-result-v1"] = "sa22-harness-repair-result-v1"
    requirement_id: Literal["sa22-independent-regression"] = "sa22-independent-regression"
    request: RepairVerificationRequest
    request_sha256: Hash
    status: Literal["verified", "failed", "incomplete"]
    checks: tuple[VerificationCheck, ...]
    baseline_ref: str | None
    final_ref: str | None


def _result(
    request: RepairVerificationRequest,
    checks: list[VerificationCheck],
    baseline_ref: str | None = None,
    final_ref: str | None = None,
) -> RepairVerificationResult:
    states = {check.status for check in checks}
    status: Literal["verified", "failed", "incomplete"] = "verified"
    if "missing" in states:
        status = "incomplete"
    elif "failed" in states:
        status = "failed"
    return RepairVerificationResult(
        request=request,
        request_sha256=request.request_sha256,
        status=status,
        checks=tuple(checks),
        baseline_ref=baseline_ref,
        final_ref=final_ref,
    )


def _missing(check: str, detail: str) -> VerificationCheck:
    return VerificationCheck(requirement_id=check, status="missing", detail=detail)


def _read_phase(
    request: RepairVerificationRequest, artifacts: ArtifactStore, phase: Phase, ref: str
) -> tuple[IndependentRegressionReport, tuple[IndependentTestReceipt, ...]]:
    final = phase == "final"
    report, receipts = load_report(
        artifacts,
        ref,
        request.plan,
        task_id=str(request.coding_id),
        experiment_id=request.request_sha256,
        phase=phase,
        tree=request.final_tree if final else request.baseline_tree,
        execution_task_id=str(request.coding_id) if final else None,
        run_id=str(request.run_id) if final else None,
        execution_epoch=request.execution_epoch if final else None,
    )
    if (
        (final and report.execution_epoch != request.execution_epoch)
        or report.image_id != request.image_id
        or report.public_tests_hash != request.existing_tests_hash
    ):
        raise ValueError("Evidence differs from the requested epoch, image or frozen tests")
    for receipt in receipts:
        if not receipt.result.complete:
            raise ValueError(f"{receipt.suite_id}: {receipt.result.detail}")
    return report, receipts


def assess(
    request: RepairVerificationRequest,
    artifacts: ArtifactStore,
    *,
    baseline_ref: str | None = None,
    final_ref: str | None = None,
) -> RepairVerificationResult:
    """Recompute against the current Engine request, using only verifier-owned CAS."""
    checks: list[VerificationCheck] = []
    phases: dict[Phase, tuple[IndependentRegressionReport, tuple[IndependentTestReceipt, ...]]] = {}
    refs: dict[Phase, str | None] = {"baseline": baseline_ref, "final": final_ref}
    for phase, ref in refs.items():
        if ref is None:
            checks.append(_missing(phase, f"Missing registered reference for the {phase} report"))
            continue
        try:
            phases[phase] = _read_phase(request, artifacts, phase, ref)
        except ValidationError:
            checks.append(_missing(phase, f"Malformed independent {phase} receipt"))
        except (DomainError, OSError, ValueError) as exc:
            checks.append(_missing(phase, f"Unverified {phase} evidence: {exc}"))
    if "baseline" in phases:
        baseline, (target, _) = phases["baseline"]
        if target.result.failure_ids == (request.expected_failure_id,):
            checks.append(
                VerificationCheck(
                    requirement_id="baseline-red",
                    status="passed",
                    detail="Frozen target assertion reproduced",
                    receipt_id=baseline.receipt_refs[0],
                )
            )
        else:
            checks.append(_missing("baseline-red", "Expected baseline assertion not reproduced"))
    if "final" in phases:
        final, receipts = phases["final"]
        for receipt, ref in zip(receipts, final.receipt_refs, strict=True):
            checks.append(
                VerificationCheck(
                    requirement_id=receipt.suite_id,
                    status="passed" if receipt.result.status == "PASS" else "failed",
                    detail=(
                        "Failed: " + ", ".join(receipt.result.failure_ids)[:500]
                        if receipt.result.failure_ids
                        else receipt.result.detail
                    ),
                    receipt_id=ref,
                )
            )
    if len(phases) == 2:
        baseline, before = phases["baseline"]
        final, after = phases["final"]
        if (
            request.final_tree == request.baseline_tree
            or baseline.environment_spec_hash != final.environment_spec_hash
            or any(
                a.environment_hash != b.environment_hash
                or {c.test_id for c in a.result.cases} != {c.test_id for c in b.result.cases}
                for a, b in zip(before, after, strict=True)
            )
        ):
            checks.append(
                _missing(
                    "comparison",
                    "A changed candidate, matching environments and "
                    "identical test inventories are required",
                )
            )
    return _result(request, checks, baseline_ref, final_ref)


def verify(
    request: RepairVerificationRequest,
    *,
    baseline: Path,
    final: Path,
    probe_root: Path,
    image_lock: Path,
    evidence: Path,
) -> RepairVerificationResult:
    """Run the controller's frozen regression on two sealed inputs with H04's read-only Broker."""
    sources = (baseline.resolve(strict=True), final.resolve(strict=True))
    evidence = evidence.resolve()
    probe_root = probe_root.resolve(strict=True)
    image_lock = image_lock.resolve(strict=True)
    for path in (*sources, probe_root, image_lock):
        if evidence.is_relative_to(path) or path.is_relative_to(evidence):
            raise ValueError("The evidence directory must be separate from verifier inputs")
    for source in sources:
        if (
            not source.is_dir()
            or probe_root.is_relative_to(source)
            or source.is_relative_to(probe_root)
            or image_lock.is_relative_to(source)
        ):
            raise ValueError("Verifier assets and image lock must be outside both source trees")
    artifacts = ArtifactStore(evidence / "artifacts")
    runner = IndependentRegressionRunner(
        artifacts,
        image_lock,
        repository=request.repository,
        task_id=str(request.coding_id),
        experiment_id=request.request_sha256,
        public_probe_root=probe_root,
    )
    if runner.image_id != request.image_id:
        return _result(request, [_missing("environment", "Sandbox image differs from the freeze")])
    try:
        frozen_tests = test_hashes(sources[0])
    except (DomainError, OSError, ValueError):
        return _result(
            request, [_missing("existing-regression", "Cannot read the baseline test freeze")]
        )
    if digest(frozen_tests) != request.existing_tests_hash:
        return _result(request, [_missing("existing-regression", "Baseline test freeze differs")])
    binding = artifacts.put(
        json.dumps(
            request.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )
    directory = evidence / "requests" / binding
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        baseline_ref, _ = runner.execute(
            sources[0],
            request.plan,
            directory / "baseline",
            phase="baseline",
            expected_tree=request.baseline_tree,
            frozen_tests=frozen_tests,
        )
        final_ref, _ = runner.execute(
            sources[1],
            request.plan,
            directory / "final",
            phase="final",
            sealed=True,
            expected_tree=request.final_tree,
            frozen_tests=frozen_tests,
            execution_task_id=str(request.coding_id),
            run_id=str(request.run_id),
            execution_epoch=request.execution_epoch,
        )
        if any(
            _tree_hash(_scan(source)[0]) != expected
            for source, expected in zip(
                sources, (request.baseline_tree, request.final_tree), strict=True
            )
        ):
            return _result(
                request, [_missing("source", "Sealed source tree differs")], baseline_ref, final_ref
            )
        return assess(request, artifacts, baseline_ref=baseline_ref, final_ref=final_ref)
    finally:
        os.close(descriptor)
