"""Independent, complete public suites on sealed read-only source copies."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from mgar_v3.domain import DomainError, digest
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.harness.broker import IsolatedExecutionBroker, issue_lease
from mgar_v3.harness.commands import CommandSession
from mgar_v3.harness.contracts import CancellationToken, CapabilityGrant, ExecutionRequest
from mgar_v3.harness.regression_inputs import test_hashes, validate_expected_failures
from mgar_v3.harness.regression_types import (
    IndependentRegressionReport,
    IndependentTestReceipt,
    RegressionPlan,
    seal,
    valid_seal,
)
from mgar_v3.harness.test_results import parse_independent_test
from mgar_v3.harness.workspace import _copy_tree_nofollow, _scan, _tree_hash


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


class IndependentRegressionRunner:
    def __init__(
        self,
        artifacts: ArtifactStore,
        image_lock: Path,
        *,
        repository: str,
        task_id: str,
        experiment_id: str,
        memory_mb: int = 256,
        nofile: int = 128,
        log_bytes: int = 1048576,
        offline_network: Literal["none", "connect-timeout-v1", "got-network-v1"] = "none",
        public_probe_root: Path | None = None,
    ) -> None:
        self.artifacts, self.image_lock = artifacts, image_lock
        self.repository, self.task_id, self.experiment_id = repository, task_id, experiment_id
        self.memory_mb, self.nofile, self.log_bytes = memory_mb, nofile, log_bytes
        self.offline_network, self.public_probe_root = offline_network, public_probe_root
        try:
            lock_bytes = image_lock.read_bytes()
            lock = json.loads(lock_bytes)
        except (OSError, ValueError, RecursionError) as exc:
            raise DomainError("SANDBOX_NOT_PREPARED", "Unreadable sandbox image lock") from exc
        image_id = lock.get("image_id") if isinstance(lock, dict) else None
        if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
            raise DomainError("SANDBOX_NOT_PREPARED", "An immutable sandbox image ID is required")
        self.image_id = image_id
        self.environment_spec_hash = digest(
            {
                "image_lock_sha256": hashlib.sha256(lock_bytes).hexdigest(),
                "image_id": self.image_id,
                "memory_mb": memory_mb,
                "nofile": nofile,
                "log_bytes": log_bytes,
                "offline_network": offline_network,
                "scope": "sealed-read-only-source-no-private-overlays",
            }
        )

    def execute(
        self,
        source: Path,
        plan: RegressionPlan,
        evidence: Path,
        *,
        phase: Literal["baseline", "final"],
        expected_tree: str,
        frozen_tests: Mapping[str, str],
        sealed: bool = False,
        execution_task_id: str | None = None,
        run_id: str | None = None,
        execution_epoch: int | None = None,
        role: Literal[
            "public_regression", "target_behavior", "structural_constraints"
        ] = "public_regression",
        cancellation: CancellationToken | None = None,
    ) -> tuple[str, IndependentRegressionReport]:
        source = source.resolve()
        token = cancellation or CancellationToken()
        files, links = _scan(source)
        before = _tree_hash(files)
        test_hash = digest(dict(sorted(frozen_tests.items())))
        receipts: list[str] = []
        detail = "All frozen public suites executed independently"
        status: Literal["PASS", "FAIL", "NOT_RUN", "BLOCKED"] = "PASS"

        def report() -> tuple[str, IndependentRegressionReport]:
            after = _tree_hash(_scan(source)[0])
            value = seal(
                IndependentRegressionReport,
                dict(
                    task_id=self.task_id,
                    experiment_id=self.experiment_id,
                    execution_task_id=execution_task_id,
                    run_id=run_id,
                    execution_epoch=execution_epoch,
                    phase=phase,
                    role=role,
                    status=status,
                    tree_hash=expected_tree,
                    observed_tree_before=before,
                    observed_tree_after=after,
                    public_tests_hash=test_hash,
                    plan_hash=plan.plan_hash,
                    environment_spec_hash=self.environment_spec_hash,
                    image_id=self.image_id,
                    suite_ids=tuple(s.suite_id for s in plan.commands),
                    receipt_refs=tuple(receipts),
                    detail=detail,
                ),
            )
            ref = self.artifacts.put(value.model_dump_json().encode())
            return ref, value

        if phase == "final" and (
            not sealed or not run_id or not execution_task_id or not execution_epoch
        ):
            status, detail = "NOT_RUN", "Final source needs original Engine seal and Run identity"
            return report()
        if before != expected_tree or links:
            status, detail = "FAIL", "Source tree or frozen public tests differ"
            return report()
        if not plan.commands or any(s.framework == "unconfigured" for s in plan.commands):
            status, detail = "NOT_RUN", "No complete frozen public command/reporter plan"
            return report()
        path = evidence / "report-ref.json"
        if path.is_file():
            try:
                ref = json.loads(path.read_bytes())["artifact_hash"]
                old, _ = load_report(
                    self.artifacts,
                    ref,
                    plan,
                    task_id=self.task_id,
                    experiment_id=self.experiment_id,
                    phase=phase,
                    tree=expected_tree,
                    role=role,
                    execution_task_id=execution_task_id,
                    run_id=run_id,
                    execution_epoch=execution_epoch,
                    environment_spec_hash=self.environment_spec_hash,
                )
                if old.public_tests_hash != test_hash:
                    raise ValueError("Frozen public tests differ")
                return ref, old
            except (ValueError, KeyError, OSError, DomainError):
                status, detail = "BLOCKED", "Existing independent evidence requires reconciliation"
                return report()
        if (evidence / "dispatch.json").exists() or evidence.exists() and any(evidence.iterdir()):
            status, detail = (
                "BLOCKED",
                "Independent execution was dispatched without a verified final receipt",
            )
            return report()
        dispatched = False
        copy_root = Path(tempfile.mkdtemp(prefix="magr-h12-regression-", dir="/tmp"))
        try:
            target = copy_root / "workspace"
            _copy_tree_nofollow(source, target, files)
            if (
                _tree_hash(_scan(target)[0]) != expected_tree
                or _tree_hash(_scan(source)[0]) != expected_tree
            ):
                raise DomainError("INDEPENDENT_TREE_DRIFT", "Source moved while copying", 409)
            # The Worker may still have access to the original path. Check test assets
            # and configuration on the exact private copy that the broker will execute.
            observed_tests = test_hashes(target)
            if any(observed_tests.get(p) != h for p, h in frozen_tests.items()):
                status, detail = "FAIL", "Source tree or frozen public tests differ"
                return report()
            if plan.package_scripts:
                try:
                    package = json.loads((target / "package.json").read_bytes())
                    scripts = package["scripts"]
                    if any(scripts.get(k) != v for k, v in plan.package_scripts.items()):
                        raise ValueError("Frozen regression scripts changed")
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    status, detail = "FAIL", "Existing public verification scripts changed"
                    return report()
            try:
                validate_expected_failures(target, plan)
            except (DomainError, OSError, ValueError):
                status, detail = "BLOCKED", "Frozen expected-failure source binding differs"
                return report()
            copy_root.chmod(0o755)
            for path_item in [target, *target.rglob("*")]:
                if not path_item.is_symlink():
                    path_item.chmod(
                        path_item.stat().st_mode | (0o555 if path_item.is_dir() else 0o444)
                    )
            try:
                _write(
                    evidence / "dispatch.json",
                    dict(
                        plan=plan.model_dump(mode="json"),
                        tree_hash=expected_tree,
                        phase=phase,
                        task_id=self.task_id,
                        experiment_id=self.experiment_id,
                        run_id=run_id,
                        environment_spec_hash=self.environment_spec_hash,
                    ),
                )
            except FileExistsError:
                status, detail = "BLOCKED", "Independent execution already dispatched"
                return report()
            dispatched = True
            for index, suite in enumerate(plan.commands):
                if token.cancelled:
                    status, detail = (
                        "BLOCKED",
                        "Independent execution cancelled; remaining suites not run",
                    )
                    break
                lease = issue_lease(
                    mode="investigate",
                    actor="h12-regression",
                    workspace_id="reg-" + uuid4().hex,
                    repository=self.repository,
                    execution_epoch=execution_epoch or 1,
                    read_paths=("",),
                    write_paths=(),
                    allowed_commands=(suite.argv[0],),
                    timeout_seconds=min(600, int(plan.timeout_seconds + 1)),
                    max_output_bytes=self.log_bytes,
                    memory_mb=self.memory_mb,
                    nofile_limit=self.nofile,
                    scratch_mb=256,
                    offline_network=self.offline_network,
                )
                grant = CapabilityGrant(
                    actor=lease.actor,
                    workspace_id=lease.workspace_id,
                    repository=self.repository,
                    read_paths=("",),
                    write_paths=(),
                    execute=True,
                    allowed_commands=lease.allowed_commands,
                    max_seconds=min(600, int(plan.timeout_seconds + 1)),
                )
                broker = IsolatedExecutionBroker(
                    target,
                    lease,
                    image_id=self.image_id,
                    public_probe=suite.public_probe,
                    public_probe_root=self.public_probe_root if suite.public_probe else None,
                )
                session = CommandSession(broker)
                try:
                    request = ExecutionRequest(
                        operation_id="reg-" + uuid4().hex,
                        purpose="test",
                        argv=suite.argv,
                        cwd=suite.cwd,
                        timeout_seconds=plan.timeout_seconds,
                        execution_epoch=lease.execution_epoch,
                    )
                    handle = session.run(request, grant, token, purpose="test")
                    finished = session.wait(handle.handle_id)
                    chunks = []
                    offset = 0
                    complete = not finished.log_truncated
                    while True:
                        page = session.read_log(handle.handle_id, offset=offset)
                        complete = (
                            complete
                            and page.offset == offset
                            and not page.truncated
                            and not page.dropped_bytes
                        )
                        chunks.append(page.data)
                        if page.eof:
                            break
                        if page.next_offset <= offset:
                            complete = False
                            break
                        offset = page.next_offset
                    raw = "".join(chunks).encode()
                    complete = (
                        complete
                        and len(raw) == finished.log_bytes
                        and hashlib.sha256(raw).hexdigest() == finished.log_sha256
                        and finished.state in {"exited", "failed"}
                    )
                    observed_after = _tree_hash(_scan(target)[0])
                    observation = parse_independent_test(
                        suite, raw.decode(), finished.exit_code, complete=complete
                    )
                    value = seal(
                        IndependentTestReceipt,
                        dict(
                            task_id=self.task_id,
                            experiment_id=self.experiment_id,
                            execution_task_id=execution_task_id,
                            run_id=run_id,
                            execution_epoch=execution_epoch,
                            phase=phase,
                            role=role,
                            suite_id=suite.suite_id,
                            plan_hash=plan.plan_hash,
                            tree_hash=expected_tree,
                            verifier_tree_before=expected_tree,
                            verifier_tree_after=observed_after,
                            public_tests_hash=test_hash,
                            public_argv=suite.public_argv,
                            argv=suite.argv,
                            cwd=suite.cwd,
                            environment_hash=finished.environment_hash,
                            environment_spec_hash=self.environment_spec_hash,
                            image_id=self.image_id,
                            command_id=finished.operation_id,
                            handle_id=finished.handle_id,
                            state=finished.state,
                            exit_code=finished.exit_code,
                            started_at=finished.started_at,
                            finished_at=datetime.now(UTC).isoformat(),
                            log_hash=self.artifacts.put(raw),
                            log_bytes=len(raw),
                            log_complete=complete,
                            log_truncated=finished.log_truncated,
                            result=observation,
                            diagnostics=finished.diagnostics,
                        ),
                    )
                    ref = self.artifacts.put(value.model_dump_json().encode())
                    receipts.append(ref)
                    _write(
                        evidence / f"command-{index}.json",
                        {"artifact_hash": ref, "receipt": value.model_dump(mode="json")},
                    )
                    if observation.status != "PASS":
                        status = (
                            "BLOCKED"
                            if observation.status in {"BLOCKED", "NOT_RUN"} or status == "BLOCKED"
                            else "FAIL"
                        )
                        detail = "One or more independent suites failed or were incomplete"
                    if observed_after != expected_tree:
                        status, detail = "FAIL", "Verifier copy changed during independent tests"
                finally:
                    session.close()
            if _tree_hash(_scan(source)[0]) != expected_tree:
                status, detail = "FAIL", "Sealed source changed during independent tests"
        except (DomainError, OSError, ValueError) as exc:
            status, detail = (
                "BLOCKED",
                "Independent execution unverified: " + getattr(exc, "code", type(exc).__name__),
            )
        finally:
            shutil.rmtree(copy_root)
        ref, report_value = report()
        if dispatched:
            _write(
                evidence / "report-ref.json",
                {"artifact_hash": ref, "receipt_id": report_value.receipt_id},
            )
        return ref, report_value


def load_report(
    artifacts: ArtifactStore,
    reference: str,
    plan: RegressionPlan,
    *,
    task_id: str,
    experiment_id: str,
    phase: Literal["baseline", "final"],
    tree: str,
    role: Literal[
        "public_regression", "target_behavior", "structural_constraints"
    ] = "public_regression",
    execution_task_id: str | None = None,
    run_id: str | None = None,
    execution_epoch: int | None = None,
    environment_spec_hash: str | None = None,
) -> tuple[IndependentRegressionReport, tuple[IndependentTestReceipt, ...]]:
    report = IndependentRegressionReport.model_validate_json(artifacts.read(reference))
    if not (
        valid_seal(report)
        and report.producer == "independent-runner"
        and report.task_id == task_id
        and report.experiment_id == experiment_id
        and report.phase == phase
        and report.role == role
        and report.tree_hash == tree
        and report.observed_tree_before == report.observed_tree_after == tree
        and report.plan_hash == plan.plan_hash
        and report.suite_ids == tuple(s.suite_id for s in plan.commands)
        and bool(plan.commands)
        and (environment_spec_hash is None or report.environment_spec_hash == environment_spec_hash)
    ):
        raise ValueError("Independent manifest, final tree or complete command scope differs")
    if phase == "final":
        if not (
            run_id
            and execution_task_id
            and execution_epoch
            and report.run_id == run_id
            and report.execution_task_id == execution_task_id
            and report.execution_epoch is not None
            and 1 <= report.execution_epoch <= execution_epoch
        ):
            raise ValueError("Independent evidence belongs to another Run/epoch")
    elif (
        report.run_id is not None
        or report.execution_task_id is not None
        or report.execution_epoch is not None
    ):
        raise ValueError("Baseline was not an independent original-tree observation")
    if (len(report.receipt_refs) < len(plan.commands)
            and report.status in {"BLOCKED", "NOT_RUN", "FAIL"}):
        # Only a sealed, in-scope manifest can describe why commands are missing.
        # The runner constructs this detail itself, independently of command output.
        raise ValueError("Independent command evidence incomplete: " + report.detail[:500])
    if (len(report.receipt_refs) != len(plan.commands)
            or len(set(report.receipt_refs)) != len(plan.commands)):
        raise ValueError("Independent command receipt inventory differs from the frozen plan")
    receipts = []
    for suite, ref in zip(plan.commands, report.receipt_refs, strict=True):
        value = IndependentTestReceipt.model_validate_json(artifacts.read(ref))
        if not (
            valid_seal(value)
            and value.task_id == report.task_id
            and value.experiment_id == report.experiment_id
            and value.run_id == report.run_id
            and value.execution_task_id == report.execution_task_id
            and value.execution_epoch == report.execution_epoch
            and value.phase == report.phase
            and value.role == role
            and value.suite_id == suite.suite_id
            and value.plan_hash == plan.plan_hash
            and value.tree_hash == tree
            and value.verifier_tree_before == value.verifier_tree_after == tree
            and value.public_tests_hash == report.public_tests_hash
            and value.public_argv == suite.public_argv
            and value.argv == suite.argv
            and value.cwd == suite.cwd
            and value.environment_spec_hash == report.environment_spec_hash
            and value.image_id == report.image_id
            and value.command_id
            and value.handle_id
        ):
            raise ValueError("Independent command receipt scope or identity differs")
        raw = artifacts.read(value.log_hash)
        complete = (
            value.log_complete
            and not value.log_truncated
            and value.state in {"exited", "failed"}
            and len(raw) == value.log_bytes
        )
        parsed = parse_independent_test(
            suite, raw.decode("utf-8"), value.exit_code, complete=complete
        )
        if parsed != value.result:
            raise ValueError("Saved counters differ from raw independent test evidence")
        receipts.append(value)
    observed = (
        "BLOCKED"
        if any(not r.result.complete for r in receipts)
        else "FAIL"
        if any(r.result.status == "FAIL" for r in receipts)
        else "PASS"
    )
    if report.status != observed:
        raise ValueError("Independent report status differs from command outcomes")
    return report, tuple(receipts)
