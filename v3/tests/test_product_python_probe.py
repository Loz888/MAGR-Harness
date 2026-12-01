"""Exercise the controller-generated asset with real Python and the same frozen bytes."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mgar_v3.domain import DomainError
from mgar_v3.harness.product_probe import freeze_python_behavior
from mgar_v3.harness.public_probe import read_asset
from mgar_v3.harness.public_probe_types import PUBLIC_PROBE_PREFIX


def freeze(project, objective, assets, root="", authorize=None):
    def read(path, *, authorize, follow_symlinks, prefix_bytes=None):
        if authorize:
            authorize(path)
        assert not follow_symlinks
        if not (project / path).is_file():
            raise DomainError("WORKSPACE_FILE_NOT_FOUND", "missing", 404)
        return (project / path).read_text()[:prefix_bytes]
    workspace = SimpleNamespace(root=project, read=read)
    return freeze_python_behavior(
        objective, assets, project_root=root, workspace=workspace, authorize=authorize,
    )


def observe(plan, assets, project):
    script = assets / plan.asset_sha256 / "probe.py"
    proc = subprocess.run(
        [sys.executable, "-B", str(script)], cwd=project,
        text=True, capture_output=True, timeout=10,
    )
    assert proc.stderr == ""
    assert proc.stdout.startswith(PUBLIC_PROBE_PREFIX) and proc.stdout.count("\n") == 1
    frame = json.loads(proc.stdout.removeprefix(PUBLIC_PROBE_PREFIX))
    assert (frame["plan_id"], frame["asset_sha256"]) == (plan.plan_id, plan.asset_sha256)
    assert [item["id"] for item in frame["cases"]] == list(plan.case_ids)
    return proc.returncode, frame["cases"][0]["status"]


def test_green_original_suite_and_frozen_assertion_red_then_green(tmp_path):
    project, assets = tmp_path / "project", tmp_path / "assets"
    project.mkdir()
    (project / "calc.py").write_text("def add(a, b): return a-b\n")
    suite = project / "test_calc.py"
    suite.write_text("import calc\ndef test_identity(): assert calc.add(2, 0) == 2\n")
    command = [sys.executable, "-B", "-m", "pytest", "-q", str(suite)]
    assert subprocess.run(command, cwd=project, timeout=20).returncode == 0
    objective = "修复计算错误。\nassert calc.add(2, 3) == 5"
    plan = freeze(project, objective, assets)
    assert observe(plan, assets, project) == (1, "assertion_failed")
    assert freeze(project, objective, assets) == plan
    (project / "calc.py").write_text("def add(a, b): return a+b\n")
    assert observe(plan, assets, project) == (0, "passed")
    changed = freeze(project, objective.replace("== 5", "== 6"), assets)
    assert (changed.plan_hash, changed.case_ids) != (plan.plan_hash, plan.case_ids)


def test_existing_single_assertion_is_extracted_and_pinned_from_selected_node(tmp_path):
    project, assets = tmp_path / "project", tmp_path / "assets"
    nested = project / "nested"
    nested.mkdir(parents=True)
    (nested / "calc.py").write_text("def add(a,b): return a-b")
    test = nested / "test_calc.py"
    test.write_text(
        "import unittest\nfrom calc import add as plus\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_sum(self): self.assertEqual(plus(2,3), 5)\n"
    )
    objective = "修复 `test_calc.py::TestCalc::test_sum`"
    plan = freeze(project, objective, assets, "nested")
    assert observe(plan, assets, project) == (1, "assertion_failed")
    test.write_text(test.read_text().replace("), 5", "), -1"))
    assert observe(plan, assets, project) == (1, "assertion_failed")
    replacement = freeze(project, objective, assets, "nested")
    assert replacement.plan_hash != plan.plan_hash
    assert observe(replacement, assets, project) == (0, "passed")


@pytest.mark.parametrize("implementation", [
    "from missing_dependency import add",
    "def add(a,b): raise AssertionError('unrelated internal assertion')",
    "def add(a,b): raise SystemExit(0)",
])
def test_unrelated_failures_never_become_target_failures(tmp_path, implementation):
    project, assets = tmp_path / "project", tmp_path / "assets"
    project.mkdir()
    (project / "calc.py").write_text(implementation)
    plan = freeze(project, "修复 `assert calc.add(2, 3) == 5`", assets)
    assert observe(plan, assets, project) == (2, "error")


@pytest.mark.parametrize("objective", [
    "修复加法",
    "修复 `assert calc.add(unknown(), 1) == 2`",
    "修复 `assert calc.add(1, 1) == 2` 和 `assert calc.add(1, 2) == 3`",
    "修复 `assert os.system('date') == 0`",
    "修复 `../secret.py::test_read`",
])
def test_ambiguous_or_nonproject_expectation_refused(tmp_path, objective):
    project = tmp_path / "project"
    project.mkdir()
    (project / "calc.py").write_text("def add(a,b): return a-b")
    with pytest.raises(DomainError):
        freeze(project, objective, tmp_path / "assets")


def test_replayed_asset_corruption_is_rejected(tmp_path):
    project, assets = tmp_path / "project", tmp_path / "assets"
    project.mkdir()
    (project / "calc.py").write_text("def add(a,b): return a+b")
    objective = "`assert calc.add(1, 2) == 3`"
    plan = freeze(project, objective, assets)
    assert read_asset(plan, assets)
    path = Path(assets, plan.asset_sha256, "probe.py")
    path.unlink()
    path.write_text("print('different bytes')")
    with pytest.raises(DomainError):
        freeze(project, objective, assets)


def test_freezing_checks_the_project_authority_on_selected_source_and_target(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "calc.py").write_text("def add(a,b): return a+b")
    (project / "test_calc.py").write_text("import calc\ndef test_ok(): assert calc.add(1,2) == 3")
    reads = []

    def guard(path):
        reads.append(path)
        if path == "calc.py":
            raise DomainError("HARNESS_READ_DENIED", "no authorization", 403)

    with pytest.raises(DomainError) as error:
        freeze(project, "test_calc.py::test_ok", tmp_path / "assets", authorize=guard)
    assert error.value.code == "HARNESS_READ_DENIED"
    assert reads == ["test_calc.py", "calc.py"]
    assert not (tmp_path / "assets").exists()
