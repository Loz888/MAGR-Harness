"""Freeze one explicitly identified Python behavior before the product worker starts."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from mgar_v3.domain import DomainError, digest
from mgar_v3.harness.assets.product_python_probe import json_value
from mgar_v3.harness.contracts import ExecutionReceipt, sha256_text
from mgar_v3.harness.public_probe import read_asset
from mgar_v3.harness.public_probe_types import PublicProbePlan
from mgar_v3.harness.regression_types import RegressionCommand, TestResult
from mgar_v3.harness.test_results import parse_independent_test
from mgar_v3.harness.workspace import TaskWorkspace

_PROGRAM = Path(__file__).with_name("assets") / "product_python_probe.py"
_NODE_ID = re.compile(r"(?<![\w/.-])([\w/.-]+\.py(?:::[A-Za-z_]\w*){1,2})(?![\w:\[])")
_HELP = (
    "请指定一条可复现的 Python 断言，例如 `assert calc.add(2, 3) == 5`，"
    "或选择含单条字面值相等断言的测试，例如 `test_calc.py::CalcTest::test_add`。"
)


def _invalid() -> DomainError:
    return DomainError("PRODUCT_BUGFIX_CASE_REQUIRED", _HELP, 422)


def _literal(node: ast.expr) -> Any:
    if sum(1 for _ in ast.walk(node)) > 256:
        raise _invalid()
    value = ast.literal_eval(node)
    if not json_value(value):
        raise _invalid()
    json.dumps(value, allow_nan=False)
    return value


def _assertion(statement: ast.stmt) -> tuple[ast.Call, ast.expr]:
    if isinstance(statement, ast.Assert) and isinstance(statement.test, ast.Compare):
        expr = statement.test
        if len(expr.ops) == 1 and isinstance(expr.ops[0], ast.Eq) and isinstance(
            expr.left, ast.Call
        ):
            return expr.left, expr.comparators[0]
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
        expr_call = statement.value
        if (ast.unparse(expr_call.func) == "self.assertEqual" and len(expr_call.args) == 2
                and isinstance(expr_call.args[0], ast.Call) and not expr_call.keywords):
            return expr_call.args[0], expr_call.args[1]
    raise _invalid()


def _test_assertion(
    source: str, names: list[str],
) -> tuple[ast.stmt, dict[str, str]]:
    tree = ast.parse(source)
    aliases: dict[str, str] = {}
    for statement in tree.body:
        if isinstance(statement, ast.ImportFrom) and statement.module and not statement.level:
            for alias in statement.names:
                aliases[alias.asname or alias.name] = f"{statement.module}.{alias.name}"
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
    body = tree.body
    if len(names) == 2:
        classes = [n for n in body if isinstance(n, ast.ClassDef) and n.name == names[0]]
        if len(classes) != 1 or classes[0].decorator_list:
            raise _invalid()
        body = classes[0].body
        if any(isinstance(n, ast.FunctionDef) and n.name in {
            "setUp", "tearDown", "setUpClass", "tearDownClass",
        } for n in body):
            raise _invalid()
    functions = [n for n in body if isinstance(n, ast.FunctionDef) and n.name == names[-1]]
    if len(functions) != 1 or functions[0].decorator_list or len(functions[0].body) != 1:
        raise _invalid()
    fn = functions[0]
    if (not fn.name.startswith("test") or fn.args.vararg or fn.args.kwarg or fn.args.kwonlyargs
            or [arg.arg for arg in (*fn.args.posonlyargs, *fn.args.args)]
            != (["self"] if len(names) == 2 else [])):
        raise _invalid()
    return fn.body[0], aliases


def _case(
    objective: str, project_root: str, workspace: TaskWorkspace,
    authorize: Callable[[str], None] | None,
) -> dict[str, Any]:
    aliases: dict[str, str] = {}
    source: dict[str, str] = {}
    examples = [
        match.group(1).strip() for match in re.finditer(r"`([^\n`]+)`", objective)
        if match.group(1).strip().startswith("assert ")
    ]
    examples.extend(line.strip() for line in objective.splitlines() if line.strip().startswith(
        "assert "
    ))
    # A function may take a node ID as a string argument. Only a selector
    # outside an explicit assertion describes a second, ambiguous case.
    selector_text = objective
    for example in examples:
        selector_text = selector_text.replace(example, "")
    nodes = _NODE_ID.findall(selector_text)
    if len(nodes) + len(examples) != 1:
        raise _invalid()
    prefix = Path(project_root)
    if prefix.is_absolute() or ".." in prefix.parts:
        raise _invalid()
    if nodes:
        file, *names = nodes[0].split("::")
        if Path(file).is_absolute() or ".." in Path(file).parts:
            raise _invalid()
        test = workspace.read(
            str(prefix / file), authorize=authorize, follow_symlinks=False,
        )
        if len(test.encode()) > 262144:
            raise _invalid()
        statement, aliases = _test_assertion(test, names)
        source = {"node_id": nodes[0], "test_sha256": hashlib.sha256(test.encode()).hexdigest()}
    else:
        body = ast.parse(examples[0]).body
        if len(body) != 1 or not isinstance(body[0], ast.Assert):
            raise _invalid()
        statement = body[0]
    call, expected = _assertion(statement)
    dotted = ast.unparse(call.func).split(".")
    dotted = aliases.get(dotted[0], dotted[0]).split(".") + dotted[1:]
    if len(dotted) < 2 or any(
        not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", part) or part.startswith("__")
        for part in dotted
    ):
        raise _invalid()
    module_file = "/".join(dotted[:-1])
    imports = []
    for root in (prefix, prefix / "src"):
        for file in (module_file + ".py", module_file + "/__init__.py"):
            try:
                workspace.read(
                    str(root / file), authorize=authorize, follow_symlinks=False, prefix_bytes=1,
                )
            except DomainError as exc:
                if exc.code != "WORKSPACE_FILE_NOT_FOUND":
                    raise
            else:
                imports.append((str(root), file))
    if len(imports) != 1:
        raise _invalid()
    kwargs = {kw.arg: _literal(kw.value) for kw in call.keywords if kw.arg is not None}
    if len(kwargs) != len(call.keywords):
        raise _invalid()
    return {
        "module": ".".join(dotted[:-1]), "function": dotted[-1],
        "args": [_literal(arg) for arg in call.args], "kwargs": kwargs,
        "expected": _literal(expected), "import_root": imports[0][0],
        "module_file": imports[0][1], "source": source,
    }


def freeze_python_behavior(
    objective: str, asset_root: Path, *, project_root: str = "", workspace: TaskWorkspace,
    authorize: Callable[[str], None] | None = None,
) -> PublicProbePlan:
    """Publish controller-owned bytes atomically; the repository only supplies example data."""
    if asset_root.resolve() != asset_root or asset_root.is_relative_to(workspace.root.resolve()):
        raise DomainError("PUBLIC_PROBE_ASSET_DENIED", "Probe storage must be external", 403)
    try:
        case = _case(objective, project_root, workspace, authorize)
    except (ValueError, SyntaxError, TypeError, RecursionError) as exc:
        raise _invalid() from exc
    key = digest(case)
    plan_id, case_id = "product-python-" + key, "example-" + key[:24]
    raw = _PROGRAM.read_bytes() + (
        f"\nmain(json.loads({json.dumps(case, sort_keys=True)!r}), {plan_id!r}, {case_id!r})\n"
    ).encode()
    plan = PublicProbePlan(
        plan_id=plan_id, asset_sha256=hashlib.sha256(raw).hexdigest(), case_ids=(case_id,),
    )
    directory = asset_root / plan.asset_sha256
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.resolve() != directory:
        raise DomainError("PUBLIC_PROBE_ASSET_DENIED", "Probe location is not canonical", 403)
    # A replay can race the first submission. Link only a fully written immutable file.
    with tempfile.NamedTemporaryFile(dir=directory) as staged:
        staged.write(raw)
        staged.flush()
        os.fsync(staged.fileno())
        os.fchmod(staged.fileno(), 0o444)
        try:
            os.link(staged.name, directory / "probe.py")
        except FileExistsError:
            pass
    read_asset(plan, asset_root)
    return plan


def suite_observation(receipt: ExecutionReceipt) -> TestResult:
    """Read the frozen verbose reporter, including case IDs and excluded outcomes."""
    command = RegressionCommand(
        suite_id="original-suite", public_argv=receipt.argv, argv=receipt.argv, cwd=receipt.cwd,
        framework="pytest" if "pytest" in receipt.argv else "unittest",
    )
    log = receipt.stdout + receipt.stderr
    return parse_independent_test(
        command, log, receipt.exit_code,
        complete=receipt.status in {"passed", "failed"} and sha256_text(log) == receipt.log_sha256,
    )


def original_suite_issue(
    baseline: ExecutionReceipt, final: ExecutionReceipt,
    before: Mapping[str, str], after: Mapping[str, str],
) -> str | None:
    """Require every original case to pass and keep its originating test file byte-identical."""
    if (baseline.argv, baseline.cwd) != (final.argv, final.cwd):
        return "Original and final suite commands differ"
    original, current = suite_observation(baseline), suite_observation(final)
    if not original.complete or not current.complete or current.status != "PASS":
        return "The original and final test inventories must be complete and every final case pass"
    original_ids = {case.test_id for case in original.cases}
    if not original_ids or not original_ids.issubset(case.test_id for case in current.cases):
        return "The final regression inventory is missing original tests"

    root = Path(baseline.cwd)
    sources: set[str] = set()
    if "pytest" in baseline.argv:
        for case in original_ids:
            relative = Path(case.split("::", 1)[0])
            if relative.is_absolute() or ".." in relative.parts:
                return "Cannot bind the pytest case to a file in the original project"
            sources.add(str(root / relative))
    else:
        # unittest's verbose ID contains the defining module and class, e.g.
        # test_sum (tests.testMath.CalcTest.test_sum). Match the original module,
        # including custom filenames and inherited cases; fail closed on ambiguity.
        for case in original_ids:
            match = re.fullmatch(r".+? \(([^()]+)\)", case)
            if not match:
                return "Cannot resolve the original unittest source module"
            parts = match[1].split(".")
            candidates = set()
            for end in reversed(range(1, len(parts))):
                candidates = {
                    str(root / ("/".join(parts[:end]) + suffix))
                    for suffix in (".py", "/__init__.py")
                }.intersection(before)
                if candidates:
                    break
            if len(candidates) != 1:
                return "Cannot uniquely identify the original unittest source file"
            sources.update(candidates)
    if any(path not in before or after.get(path) != before[path] for path in sources):
        return "An originally collected test file was changed or removed"
    return None
