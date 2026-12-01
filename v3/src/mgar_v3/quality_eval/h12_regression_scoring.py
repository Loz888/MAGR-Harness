"""Recompute independent regression observations from immutable CAS and raw logs."""

from __future__ import annotations

from typing import Any

from mgar_v3.domain import DomainError
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.harness.independent_runner import load_report as load_report
from mgar_v3.harness.regression_types import (
    DimensionReceipt,
    IndependentComparison,
    RegressionPlan,
    seal,
)


def compare_reports(
    artifacts: ArtifactStore,
    plan: RegressionPlan,
    *,
    baseline_ref: str | None,
    final_ref: str | None,
    baseline_tree: str,
    final_tree: str,
    task_id: str,
    experiment_id: str,
    execution_task_id: str | None,
    run_id: str | None,
    execution_epoch: int | None,
) -> IndependentComparison:
    values: dict[str, Any] = dict(
        status="NOT_RUN",
        comparable=False,
        new_regression_failures=None,
        final_regression_status="NOT_RUN",
        baseline_ref=baseline_ref,
        final_ref=final_ref,
        baseline_tree=baseline_tree,
        final_tree=final_tree,
        plan_hash=plan.plan_hash,
        detail="Independent baseline and final full-suite receipts are required",
    )
    if not baseline_ref or not final_ref:
        return seal(IndependentComparison, values)
    try:
        final, after = load_report(
            artifacts,
            final_ref,
            plan,
            task_id=task_id,
            experiment_id=experiment_id,
            phase="final",
            tree=final_tree,
            execution_task_id=execution_task_id,
            run_id=run_id,
            execution_epoch=execution_epoch,
        )
        values["final_regression_status"] = final.status
        if all(r.result.failure_ids is not None for r in after):
            values["final_failures"] = tuple(
                sorted(
                    r.suite_id + "::" + name for r in after for name in r.result.failure_ids or ()
                )
            )
        baseline, before = load_report(
            artifacts,
            baseline_ref,
            plan,
            task_id=task_id,
            experiment_id=experiment_id,
            phase="baseline",
            tree=baseline_tree,
        )
        if not (
            baseline.environment_spec_hash == final.environment_spec_hash
            and baseline.image_id == final.image_id
            and baseline.public_tests_hash == final.public_tests_hash
            and all(r.result.complete for r in (*before, *after))
        ):
            raise ValueError("Baseline/final environment, frozen tests or coverage is incomplete")
        before_ids: set[str] = set()
        after_ids: set[str] = set()
        for old, new in zip(before, after, strict=True):
            if old.environment_hash != new.environment_hash or {
                c.test_id for c in old.result.cases
            } != {c.test_id for c in new.result.cases}:
                raise ValueError("Baseline and final test identities or actual environment differ")
            before_ids.update(old.suite_id + "::" + name for name in old.result.failure_ids or ())
            after_ids.update(new.suite_id + "::" + name for name in new.result.failure_ids or ())
        introduced = tuple(sorted(after_ids - before_ids))
        values.update(
            status="FAIL" if after_ids else "PASS",
            comparable=True,
            new_regression_failures=len(introduced),
            baseline_failures=tuple(sorted(before_ids)),
            final_failures=tuple(sorted(after_ids)),
            introduced_failures=introduced,
            detail="Complete matching frozen scopes; failure identities compared independently",
        )
    except (DomainError, ValueError, KeyError, TypeError, AttributeError) as exc:
        values.update(
            status="BLOCKED",
            detail="Independent evidence not comparable: "
            + (getattr(exc, "code", None) or str(exc))[:500],
        )
    return seal(IndependentComparison, values)


def comparison_metrics(value: IndependentComparison) -> dict[str, Any]:
    data = value.model_dump(mode="json")
    return {
        "scoring_protocol": "harness-independent-regression-v1",
        "new_regression_failures": value.new_regression_failures,
        "regression_evidence_known": value.comparable,
        "regression_evidence_status": value.status,
        "regression_evidence_scope": "independent_full_public",
        "regression_comparison_receipt": value.receipt_id,
        "regression_baseline_verified": value.comparable,
        "regression_final_tree": value.final_tree,
        "regression_baseline_failures": data["baseline_failures"],
        "regression_final_failures": data["final_failures"],
        "regression_introduced_failures": data["introduced_failures"],
        "independent_public_regression_status": value.final_regression_status,
        "regression_detail": value.detail,
    }


def unverified_metrics(
    reason: str = "Independent authoritative receipts unavailable",
) -> dict[str, Any]:
    dimensions = {}
    for kind in (
        "target_behavior",
        "public_regression",
        "independent_judge",
        "structural_constraints",
        "execution_integrity",
    ):
        value = seal(
            DimensionReceipt,
            dict(
                kind=kind,
                status="NOT_RUN",
                required=kind not in {"target_behavior", "structural_constraints"},
                tree_hash=None,
                evidence_refs=(),
                detail=reason,
            ),
        )
        dimensions[kind] = value.model_dump(mode="json")
    return {
        "dimensions": dimensions,
        "scoring_protocol": "harness-independent-regression-v1",
        "new_regression_failures": None,
        "regression_evidence_known": False,
        "regression_evidence_status": "NOT_RUN",
        "regression_evidence_scope": "independent_full_public",
        "independent_public_regression_status": "NOT_RUN",
        "regression_detail": reason,
    }
