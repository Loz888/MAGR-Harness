"""Freeze and check existing test sources and configuration for isolated verification."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from mgar_v3.domain import DomainError, digest
from mgar_v3.harness.regression_types import RegressionPlan
from mgar_v3.harness.workspace import WorkspaceLimits, _open_read_target, _scan


def test_hashes(workspace: Path) -> dict[str, str]:
    """Freeze existing tests/configuration before the model can edit anything."""
    hashes = _scan(Path(workspace))[0]
    result = {}
    for path, value in hashes.items():
        name = Path(path).name
        if (
            set(Path(path).parts) & {"tests", "test", "verification"}
            or name.startswith("test_")
            or name.endswith("_test.go")
            or name
            in {
                "conftest.py",
                "pytest.ini",
                ".coveragerc",
                "pyproject.toml",
                "setup.cfg",
                "tox.ini",
                ".mocharc.json",
                ".mocharc.js",
                "ava.config.js",
                "ava.config.mjs",
                "tsconfig.json",
            }
        ):
            result[path] = value
    if "package.json" in hashes:
        with _open_read_target(workspace, "package.json") as (fd, _canonical):
            with os.fdopen(os.dup(fd), "rb") as stream:
                limit = WorkspaceLimits().max_file_bytes
                raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise DomainError("WORKSPACE_LIMIT", "Package manifest exceeds byte budget", 413)
        try:
            parsed = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise DomainError("INVALID_PROJECT_CONFIGURATION", "Invalid package manifest") from exc
        if not isinstance(parsed, dict) or not isinstance(parsed.get("scripts", {}), dict):
            raise DomainError(
                "INVALID_PROJECT_CONFIGURATION", "Package manifest and scripts must be objects"
            )
        scripts = parsed.get("scripts", {})
        result["package.json::scripts.test"] = digest(scripts.get("test"))
        result["package.json::test-configuration"] = digest(
            {
                "pretest": scripts.get("pretest"),
                "posttest": scripts.get("posttest"),
                **{name: parsed.get(name) for name in ("ava", "mocha", "jest")},
            }
        )
    # Additions of configuration/conftest files can disable collection just as
    # edits can. Model-added ordinary tests remain permitted.
    result["::test-configuration-paths"] = digest(
        sorted(
            path
            for path in hashes
            if Path(path).name
            in {
                "conftest.py",
                "pytest.ini",
                ".coveragerc",
                "pyproject.toml",
                "setup.cfg",
                "tox.ini",
                ".mocharc.json",
                ".mocharc.js",
                "ava.config.js",
                "ava.config.mjs",
                "tsconfig.json",
                "package.json",
            }
        )
    )
    return result


test_hashes.__test__ = False  # type: ignore[attr-defined]


def validate_expected_failures(source: Path, plan: RegressionPlan) -> None:
    for command in plan.commands:
        for identity, item in command.expected_failure_sources.items():
            path = source / item.path
            if (
                Path(item.path).is_absolute()
                or ".." in Path(item.path).parts
                or not path.resolve().is_relative_to(source.resolve())
                or any(p.is_symlink() for p in (path, *path.parents))
                or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != item.sha256
            ):
                raise DomainError("EXPECTED_FAILURE_SOURCE_CHANGED", "Original AVA source differs")
            lines = path.read_text().splitlines()
            call = lines[item.line - 1] if item.line <= len(lines) else ""
            marker = re.search(r"\btest(?:\.serial)?\.failing\(\s*(['\"])(.*?)\1\s*,", call)
            if (
                marker is None
                or marker[2] != item.title
                or item.title not in identity
                or command.expected_exceptions.get(identity) != "xfailed"
            ):
                raise DomainError("EXPECTED_FAILURE_SOURCE_CHANGED", "AVA declaration differs")
