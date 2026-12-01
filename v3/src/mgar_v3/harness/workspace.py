"""H03 workspace registration, isolation and change protection.

A local project becomes usable only after an operator explicitly registers its
absolute root.  Every task then receives its own copy; the registered directory
is never used as a worktree and is only written by an explicit ``apply_back``
after every target pre-image hash has been rechecked. Git metadata and submodule
checkouts are never materialized. Internal relative symlinks retain their exact
targets; host reads resolve them through no-follow directory descriptors.
Git commands run with hooks, fsmonitor and optional locks disabled.
"""

from __future__ import annotations

import difflib
import fcntl
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import Field

from mgar_v3.domain import DomainError, Model, digest
from mgar_v3.evidence.artifacts import ArtifactStore
from mgar_v3.harness.contracts import (
    CancellationToken,
    HarnessToolCall,
    HarnessToolResult,
    ToolContext,
    ToolSpec,
    WorkspaceEdit,
    WorkspaceSnapshot,
    is_workspace_artifact,
    normalize_relative_path,
)
from mgar_v3.harness.incremental import check_output_budget, output_bytes, protocol, staged_content
from mgar_v3.repository_analysis.domain import parse_repository_url, validate_commit

MANIFEST_VERSION = "harness-workspace-v1"
REGISTRATION_VERSION = "harness-workspace-registration-v1"
APPLY_VERSION = "harness-apply-receipt-v1"
_WORKSPACE_LOCKS: dict[tuple[int, int, int], threading.RLock] = {}
_WORKSPACE_LOCKS_GUARD = threading.Lock()
_WORKSPACE_LOCK_DEPTH = threading.local()


def _git_environment() -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1",
            "GIT_ALLOW_PROTOCOL": "https:file",
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    return environment


def _git_command(source: Path, args: Sequence[str], *, hooks: Path) -> list[str]:
    """Central Git invocation with host-side repository code disabled.

    Hooks, fsmonitor, untracked cache, submodule recursion and external diff
    are disabled on every command so no repository-configured process runs
    during registration, dirty inventory or materialization.
    """

    return [
        "git",
        "-C",
        str(source),
        "-c",
        f"core.hooksPath={hooks}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        "submodule.recurse=false",
        "-c",
        "fetch.recurseSubmodules=false",
        "-c",
        "diff.external=",
        "-c",
        "core.pager=cat",
        *args,
    ]


def _git(source: Path, args: Sequence[str], *, hooks: Path) -> str:
    try:
        result = subprocess.run(
            _git_command(source, args, hooks=hooks),
            capture_output=True,
            env=_git_environment(),
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DomainError("WORKSPACE_GIT_FAILED", "Git command could not run", 502) from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise DomainError(
            "WORKSPACE_GIT_FAILED", (detail[-1] if detail else "git command failed")[:300], 502
        )
    return result.stdout.decode("utf-8", "replace").strip()


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def _source_sha(path: Path) -> str | None:
    if path.is_symlink():
        raise DomainError("WORKSPACE_SYMLINK_DENIED", "Path is a symlink", 403)
    if not path.is_file():
        return None
    return _file_sha256(path)


@contextmanager
def _source_lock(root: Path) -> Iterator[None]:
    """Cross-process exclusive lock on the registered source directory.

    The lock is taken on the directory inode, so separate registries, threads
    and processes that apply back to the same source share one critical
    section without creating a lock file inside the user project.
    """

    inode = root.stat()
    key = (os.getpid(), inode.st_dev, inode.st_ino)
    with _WORKSPACE_LOCKS_GUARD:
        lock = _WORKSPACE_LOCKS.setdefault(key, threading.RLock())
    with lock:
        depths: dict[tuple[int, int, int], int] = getattr(_WORKSPACE_LOCK_DEPTH, "depths", {})
        _WORKSPACE_LOCK_DEPTH.depths = depths
        depth = depths.get(key, 0)
        depths[key] = depth + 1
        if depth:
            try:
                yield
            finally:
                depths[key] -= 1
            return
        descriptor = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            depths.pop(key, None)
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def _read_text_nofollow(path: Path) -> str:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as handle:
        return handle.read().decode("utf-8")


def _patch_filename(name: str) -> str:
    # Git accepts C-quoted header paths, including octal-escaped control bytes.
    if all(char.isprintable() and char not in {' ', '"', '\\'} for char in name):
        return name
    escaped = "".join(
        f"\\{ord(char):03o}" if ord(char) < 32 or char in '\\"' or ord(char) == 127 else char
        for char in name
    )
    return f'"{escaped}"'


def _write_json_atomic(directory: Path, name: str, payload: dict[str, Any]) -> None:
    """Write JSON through a fresh O_EXCL temp file and atomic replace.

    The temp name is random and created with O_EXCL|O_NOFOLLOW semantics, so a
    pre-existing symlink cannot redirect the write outside the directory.
    """

    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, directory / name)
        directory_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def _check_relative(path: str) -> str:
    relative = normalize_relative_path(path)
    if any(part.lower() in {".git", ".mgar"} for part in relative.split("/")):
        raise DomainError(
            "WORKSPACE_PATH_DENIED", "Git or harness metadata is not a workspace path", 403
        )
    return relative


def _safe_target(root: Path, relative: str) -> Path:
    target = root.joinpath(*relative.split("/"))
    current = root
    for part in relative.split("/"):
        current = current / part
        if current.is_symlink():
            raise DomainError("WORKSPACE_SYMLINK_DENIED", "Path traverses a symlink", 403)
    parent = target.parent.resolve()
    resolved_root = root.resolve()
    if parent != resolved_root and resolved_root not in parent.parents:
        raise DomainError("WORKSPACE_PATH_DENIED", "Path escapes the workspace", 403)
    return target


@contextmanager
def _open_read_target(
    root: Path,
    relative: str,
    *,
    authorize: Callable[[str], None] | None = None,
    allow_environment_hash: bool = False,
    follow_symlinks: bool = True,
) -> Iterator[tuple[int, str]]:
    """Open a bounded internal link chain without ever following a host link.

    Each directory is pinned by an fd. The final canonical name is authorized
    after opening it, so a link replacement cannot turn a checked name into an
    unchecked host read. Missing paths, special files and cycles fail closed.
    """
    relative = _check_relative(relative)
    if not allow_environment_hash and ".env" in relative.lower().split("/"):
        raise DomainError("WORKSPACE_PATH_DENIED", "Protected environment path", 403)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    descriptor: int | None = None
    try:
        pending = relative.split("/") if relative else []
        resolved: list[str] = []
        links = 0
        while pending:
            part = pending.pop(0)
            if part in {"", "."}:
                continue
            if part == "..":
                if not resolved:
                    raise DomainError("WORKSPACE_SYMLINK_DENIED", "Symlink escapes workspace", 403)
                resolved.pop()
                continue
            _check_relative(part)
            if part.lower() == ".env" and not allow_environment_hash:
                raise DomainError("WORKSPACE_PATH_DENIED", "Protected environment path", 403)
            parent_fd = os.dup(root_fd)
            try:
                for component in resolved:
                    child_fd = os.open(
                        component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
                    )
                    os.close(parent_fd)
                    parent_fd = child_fd
                info = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    if not follow_symlinks:
                        raise DomainError("WORKSPACE_SYMLINK_DENIED", "Symlink is not allowed", 403)
                    links += 1
                    if links > 40:
                        raise DomainError("WORKSPACE_SYMLINK_DENIED", "Symlink cycle or limit", 403)
                    raw = os.readlink(part, dir_fd=parent_fd)
                    if not raw or raw.startswith("/") or "\\" in raw or "\x00" in raw:
                        raise DomainError(
                            "WORKSPACE_SYMLINK_DENIED", "External symlink target", 403
                        )
                    if ".env" in (component.lower() for component in raw.split("/")):
                        raise DomainError(
                            "WORKSPACE_SYMLINK_DENIED", "Protected symlink target", 403
                        )
                    # Interpret '..' after intermediate links, exactly as the
                    # filesystem does. Lexical normalization changes semantics.
                    pending = raw.split("/") + pending
                    continue
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise DomainError("WORKSPACE_PATH_DENIED", "Special workspace file", 403)
                if pending and not stat.S_ISDIR(info.st_mode):
                    raise DomainError("WORKSPACE_PATH_DENIED", "Non-directory link parent", 403)
                resolved.append(part)
            finally:
                os.close(parent_fd)
        canonical = "/".join(resolved)
        if links and is_workspace_artifact(canonical):
            raise DomainError("WORKSPACE_SYMLINK_DENIED", "Symlink targets excluded metadata", 403)
        descriptor = os.dup(root_fd)
        for index, component in enumerate(resolved):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if index < len(resolved) - 1:
                flags |= os.O_DIRECTORY
            child_fd = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child_fd
        info = os.fstat(descriptor)
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise DomainError("WORKSPACE_PATH_DENIED", "Special workspace file", 403)
        if authorize is not None:
            authorize(canonical)
        yield descriptor, canonical
    except OSError as exc:
        if exc.errno in {40, 20}:  # ELOOP / ENOTDIR: a path changed into a symlink.
            raise DomainError("WORKSPACE_SYMLINK_DENIED", "Workspace path changed", 403) from exc
        raise
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(root_fd)


def _symlink_hash(root: Path, relative: str) -> str:
    # Type tagging prevents a regular file containing the target string from
    # having the same tree identity. Raw target spelling is deliberately bound.
    return "symlink:" + hashlib.sha256(os.fsencode(os.readlink(root / relative))).hexdigest()


def _read_regular_bytes(root: Path, relative: str, limit: int) -> bytes:
    with _open_read_target(root, relative, allow_environment_hash=True) as (fd, canonical):
        if canonical != relative or not stat.S_ISREG(os.fstat(fd).st_mode):
            raise DomainError("WORKSPACE_SYMLINK_DENIED", "File changed during scan", 403)
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise DomainError("WORKSPACE_LIMIT", "Workspace file exceeds byte budget", 413)
        return data


@contextmanager
def _open_write_parent(root: Path, relative: str, *, create: bool = False) -> Iterator[int]:
    """Pin every write parent; replacing a checked directory cannot redirect edits."""
    _safe_target(root, relative)
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative.split("/")[:-1]:
            try:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
                )
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, mode=0o755, dir_fd=descriptor)
                os.fsync(descriptor)
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
                )
            os.close(descriptor)
            descriptor = child
        yield descriptor
    except OSError as exc:
        if exc.errno in {40, 20}:
            raise DomainError("WORKSPACE_SYMLINK_DENIED", "Write parent changed", 403) from exc
        raise
    finally:
        os.close(descriptor)


def _scan(
    root: Path, limits: WorkspaceLimits | None = None, *,
    excluded_paths: frozenset[str] = frozenset(),
) -> tuple[dict[str, str], list[str]]:
    """Hash regular files and exact link identities; report unsafe links separately."""

    limits = limits or WorkspaceLimits()
    hashes: dict[str, str] = {}
    excluded: list[str] = []
    total = 0
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        directories[:] = sorted(
            name
            for name in directories
            if not is_workspace_artifact((current_path / name).relative_to(root).as_posix())
            and (current_path / name).relative_to(root).as_posix() not in excluded_paths
        )
        for name in sorted(directories):
            if (current_path / name).is_symlink():
                files.append(name)
                directories.remove(name)
        for name in sorted(files):
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if is_workspace_artifact(relative) or relative in excluded_paths:
                continue
            if path.is_symlink():
                if len(hashes) >= limits.max_files:
                    raise DomainError("WORKSPACE_LIMIT", "Workspace exceeds file budget", 413)
                hashes[relative] = _symlink_hash(root, relative)
                try:
                    with _open_read_target(root, relative):
                        pass
                except (DomainError, OSError):
                    excluded.append(relative)
                continue
            if not path.is_file():
                continue
            if len(hashes) >= limits.max_files:
                raise DomainError("WORKSPACE_LIMIT", "Workspace exceeds its file budget", 413)
            data = _read_regular_bytes(root, relative, limits.max_file_bytes)
            size = len(data)
            total += size
            if total > limits.max_total_bytes:
                raise DomainError("WORKSPACE_LIMIT", "Workspace exceeds its byte budget", 413)
            hashes[relative] = hashlib.sha256(data).hexdigest()
    return hashes, sorted(excluded)


def _tree_hash(hashes: Mapping[str, str]) -> str:
    return digest(dict(sorted(hashes.items())))


def _copy_tree_nofollow(
    source: Path,
    destination: Path,
    expected: Mapping[str, str],
    *,
    limits: WorkspaceLimits | None = None,
) -> None:
    """Copy a captured tree without dereferencing a moving source pathname.

    The verifier uses an unshared destination. Link spelling and regular bytes
    must match the captured inventory, and both trees are rechecked after copy.
    """
    limits = limits or WorkspaceLimits()
    destination.mkdir()
    for current, directories, _ in os.walk(source, followlinks=False):
        current_path = Path(current)
        directories[:] = sorted(
            name
            for name in directories
            if not is_workspace_artifact((current_path / name).relative_to(source).as_posix())
            and name != ".env"
            and not (current_path / name).is_symlink()
        )
        for name in directories:
            relative = (current_path / name).relative_to(source).as_posix()
            with _open_read_target(source, relative) as (fd, canonical):
                if canonical != relative or not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise DomainError(
                        "WORKSPACE_STALE", "Source directory changed during copy", 409
                    )
            (destination / relative).mkdir(parents=True, exist_ok=True)
    links: list[tuple[str, str]] = []
    for relative, expected_hash in sorted(expected.items()):
        _check_relative(relative)
        if expected_hash.startswith("symlink:"):
            parent = Path(relative).parent.as_posix()
            with _open_read_target(source, "" if parent == "." else parent) as (fd, canonical):
                if canonical != ("" if parent == "." else parent):
                    raise DomainError("WORKSPACE_STALE", "Link parent changed during copy", 409)
                raw = os.readlink(Path(relative).name, dir_fd=fd)
            actual = "symlink:" + hashlib.sha256(os.fsencode(raw)).hexdigest()
            if actual != expected_hash:
                raise DomainError("WORKSPACE_STALE", "Link target changed during copy", 409)
            links.append((relative, raw))
            continue
        with _open_read_target(source, relative) as (fd, canonical):
            info = os.fstat(fd)
            if canonical != relative or not stat.S_ISREG(info.st_mode):
                raise DomainError("WORKSPACE_STALE", "Source file changed during copy", 409)
            with os.fdopen(os.dup(fd), "rb") as stream:
                data = stream.read(limits.max_file_bytes + 1)
            if (
                len(data) > limits.max_file_bytes
                or hashlib.sha256(data).hexdigest() != expected_hash
            ):
                raise DomainError("WORKSPACE_STALE", "Source bytes changed during copy", 409)
            mode = info.st_mode & 0o777
        with _open_write_parent(destination, relative, create=True) as parent_fd:
            output = os.open(
                Path(relative).name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                mode,
                dir_fd=parent_fd,
            )
            with os.fdopen(output, "wb") as stream:
                stream.write(data)
                os.fchmod(stream.fileno(), mode)
    for relative, raw in links:
        with _open_write_parent(destination, relative, create=True) as parent_fd:
            os.symlink(raw, Path(relative).name, dir_fd=parent_fd)
    source_hashes, source_unsafe = _scan(source, limits)
    copied_hashes, copied_unsafe = _scan(destination, limits)
    if source_unsafe or copied_unsafe or source_hashes != expected or copied_hashes != expected:
        raise DomainError("WORKSPACE_STALE", "Source or copied tree changed during copy", 409)


class WorkspaceLimits(Model):
    max_files: Annotated[int, Field(ge=1, le=200_000)] = 5_000
    max_total_bytes: Annotated[int, Field(ge=1, le=1_000_000_000)] = 50_000_000
    max_file_bytes: Annotated[int, Field(ge=1, le=100_000_000)] = 8_000_000
    max_output_bytes: Annotated[int, Field(ge=1, le=100_000_000)] = 65_536
    max_replacements: Annotated[int, Field(ge=1, le=512)] = 64


class DirtyEntry(Model):
    path: str
    status: Literal["modified", "added", "untracked", "deleted", "renamed", "typechange"]
    sha256: str | None = None
    size: Annotated[int, Field(ge=0)] = 0


class DirtyInventory(Model):
    entries: list[DirtyEntry]
    tracked_changes: Annotated[int, Field(ge=0)]
    untracked_files: Annotated[int, Field(ge=0)]
    inventory_hash: str

    @classmethod
    def build(cls, entries: list[DirtyEntry]) -> DirtyInventory:
        payload = [item.model_dump(mode="json") for item in sorted(entries, key=lambda e: e.path)]
        return cls(
            entries=sorted(entries, key=lambda e: e.path),
            tracked_changes=sum(item.status != "untracked" for item in entries),
            untracked_files=sum(item.status == "untracked" for item in entries),
            inventory_hash=digest(payload),
        )


class Registration(Model):
    schema_version: str = REGISTRATION_VERSION
    workspace_id: str
    kind: Literal["local", "github"]
    repository: str
    base_commit: str
    registered_by: str
    registered_at: str
    source_root_sha256: str
    remote: str = ""
    limits: WorkspaceLimits
    registration_hash: str

    def computed_hash(self) -> str:
        return digest(self.model_dump(mode="json", exclude={"registration_hash"}))


class WorkspaceManifest(Model):
    schema_version: str = MANIFEST_VERSION
    workspace_id: str
    task_id: str
    kind: Literal["local", "github"]
    repository: str
    base_commit: str
    tree_hash: str
    baseline_hash: str
    dirty: DirtyInventory
    excluded: list[str]
    created_at: str
    manifest_hash: str

    def computed_hash(self) -> str:
        return digest(self.model_dump(mode="json", exclude={"manifest_hash"}))


class ApplyConflict(Model):
    path: str
    reason: Literal["stale", "missing", "symlink", "denied", "stale_workspace"]
    expected_sha256: str | None
    actual_sha256: str | None


class ApplyReceipt(Model):
    schema_version: str = APPLY_VERSION
    workspace_id: str
    task_id: str
    status: Literal["applied", "conflict"]
    applied: list[str]
    conflicts: list[ApplyConflict]
    tree_before: str
    tree_after: str
    receipt_hash: str

    def computed_hash(self) -> str:
        return digest(self.model_dump(mode="json", exclude={"receipt_hash"}))


class WorkspaceRegistry:
    """Operator-scoped project registration and isolated task workspaces."""

    def __init__(self, root: Path, *, limits: WorkspaceLimits | None = None) -> None:
        self.root = Path(root).resolve()
        self.limits = limits or WorkspaceLimits()
        self.root.mkdir(parents=True, exist_ok=True)
        self._hooks = self.root / ".empty-hooks"
        self._hooks.mkdir(exist_ok=True)
        self._sources: dict[str, Path] = {}

    # -- registration ---------------------------------------------------

    def register_local(self, source: str | Path, *, actor: str) -> Registration:
        path = Path(source)
        if not path.is_absolute():
            raise DomainError(
                "WORKSPACE_REGISTRATION_DENIED",
                "A local project must be registered with an absolute operator path",
                403,
            )
        if path.is_symlink():
            raise DomainError("WORKSPACE_PATH_DENIED", "Registered root is a symlink", 403)
        root = path.resolve()
        if not root.is_dir():
            raise DomainError(
                "WORKSPACE_REGISTRATION_DENIED", "Registered root is not a directory", 404
            )
        base_commit = "0" * 40
        repository = f"local/{root.name.lower() or 'project'}"
        try:
            remote = _git(root, ["remote", "get-url", "origin"], hooks=self._hooks)
            identity, _, _ = parse_repository_url(remote)
            repository = identity.full_name.lower()
        except DomainError:
            remote = ""
        try:
            head = _git(root, ["rev-parse", "HEAD"], hooks=self._hooks)
            if len(head) == 40 and all(character in "0123456789abcdef" for character in head):
                base_commit = head
        except DomainError:
            pass
        workspace_id = digest(
            {
                "kind": "local",
                "root": str(root),
                "repository": repository,
                "base_commit": base_commit,
            }
        )[:20]
        registration = Registration(
            workspace_id=workspace_id,
            kind="local",
            repository=repository,
            base_commit=base_commit,
            registered_by=actor,
            registered_at=datetime.now(UTC).isoformat(),
            source_root_sha256=hashlib.sha256(str(root).encode()).hexdigest(),
            remote=remote,
            limits=self.limits,
            registration_hash="",
        )
        registration = registration.model_copy(
            update={"registration_hash": registration.computed_hash()}
        )
        self._write_registration(registration)
        self._sources[registration.workspace_id] = root
        return registration

    def register_github(self, url: str, commit: str, *, actor: str) -> Registration:
        try:
            identity, _, _ = parse_repository_url(url)
        except ValueError as exc:
            raise DomainError(
                "WORKSPACE_REGISTRATION_DENIED", "GitHub URL is invalid", 403
            ) from exc
        try:
            fixed = validate_commit(commit)
        except ValueError as exc:
            raise DomainError(
                "WORKSPACE_REGISTRATION_DENIED", "A fixed commit is required", 400
            ) from exc
        repository = identity.full_name.lower()
        workspace_id = digest({"kind": "github", "repository": repository, "commit": fixed})[:20]
        registration = Registration(
            workspace_id=workspace_id,
            kind="github",
            repository=repository,
            base_commit=fixed,
            registered_by=actor,
            registered_at=datetime.now(UTC).isoformat(),
            source_root_sha256="",
            remote=f"https://github.com/{repository}",
            limits=self.limits,
            registration_hash="",
        )
        registration = registration.model_copy(
            update={"registration_hash": registration.computed_hash()}
        )
        self._write_registration(registration)
        return registration

    def _write_registration(self, registration: Registration) -> None:
        directory = self.root / registration.workspace_id
        directory.mkdir(parents=True, exist_ok=True)
        if directory.is_symlink():
            raise DomainError("WORKSPACE_PATH_DENIED", "Registration directory is a symlink", 403)
        _write_json_atomic(directory, "registration.json", registration.model_dump(mode="json"))

    def load(self, workspace_id: str) -> Registration:
        directory = self.root / workspace_id
        if directory.is_symlink():
            raise DomainError("WORKSPACE_PATH_DENIED", "Registration directory is a symlink", 403)
        target = _safe_target(directory, "registration.json")
        try:
            registration = Registration.model_validate_json(_read_text_nofollow(target))
        except (OSError, ValueError) as exc:
            raise DomainError(
                "WORKSPACE_NOT_REGISTERED", "Workspace registration is absent or invalid", 404
            ) from exc
        if registration.registration_hash != registration.computed_hash():
            raise DomainError("WORKSPACE_MANIFEST_MISMATCH", "Registration hash changed", 409)
        return registration

    # -- task workspaces ------------------------------------------------

    def create_task_workspace(
        self,
        registration: Registration,
        task_id: str,
        *,
        source_root: Path | None = None,
    ) -> TaskWorkspace:
        key = digest({"workspace_id": registration.workspace_id, "task_id": task_id})[:20]
        directory = self.root / registration.workspace_id / "tasks" / key
        if directory.exists():
            raise DomainError("WORKSPACE_CONFLICT", "Task workspace already exists", 409)
        directory.mkdir(parents=True)
        if registration.kind == "github":
            from mgar_v3.repository_analysis.workspace import RepositoryWorkspace
            from mgar_v3.repository_analysis.workspace import (
                WorkspaceLimits as RepositoryWorkspaceLimits,
            )

            repository_workspace = RepositoryWorkspace(
                self.root / registration.workspace_id / "sources",
                repository=registration.repository,
                commit=registration.base_commit,
                remote=registration.remote,
                run_id=key,
                limits=RepositoryWorkspaceLimits(
                    max_files=self.limits.max_files,
                    max_total_bytes=self.limits.max_total_bytes,
                    max_file_bytes=self.limits.max_file_bytes,
                ),
            )
            repository_manifest = repository_workspace.prepare()
            shutil.copytree(
                repository_workspace.worktree,
                directory,
                ignore=shutil.ignore_patterns(".git"),
                symlinks=False,
                dirs_exist_ok=True,
            )
            excluded: list[str] = [item.path for item in repository_manifest.exclusions]
            base_hashes, discovered = _scan(directory, self.limits)
            excluded = sorted(set(excluded) | set(discovered))
            dirty = DirtyInventory.build([])
        else:
            source_path = self._source_root(registration, source_root)
            excluded = self._copy_local(source_path, directory)
            base_hashes, discovered = _scan(directory, self.limits)
            excluded = sorted(set(excluded) | set(discovered))
            dirty = self._dirty_inventory(source_path)
        baseline = {
            "schema_version": MANIFEST_VERSION,
            "workspace_id": registration.workspace_id,
            "task_id": task_id,
            "files": base_hashes,
        }
        state = directory / ".mgar"
        state.mkdir(exist_ok=True)
        _write_json_atomic(state, "baseline.json", baseline)
        self._store_baseline_text(directory)
        manifest = WorkspaceManifest(
            workspace_id=registration.workspace_id,
            task_id=task_id,
            kind=registration.kind,
            repository=registration.repository,
            base_commit=registration.base_commit,
            tree_hash=_tree_hash(base_hashes),
            baseline_hash=digest(base_hashes),
            dirty=dirty,
            excluded=excluded,
            created_at=datetime.now(UTC).isoformat(),
            manifest_hash="",
        )
        manifest = manifest.model_copy(update={"manifest_hash": manifest.computed_hash()})
        _write_json_atomic(state, "manifest.json", manifest.model_dump(mode="json"))
        return TaskWorkspace(directory, manifest, registration, self.limits)

    def open_task_workspace(
        self, registration: Registration, task_id: str, *, allow_unreconciled: bool = False
    ) -> TaskWorkspace:
        key = digest({"workspace_id": registration.workspace_id, "task_id": task_id})[:20]
        directory = self.root / registration.workspace_id / "tasks" / key
        state = directory / ".mgar"
        if state.is_symlink() or not state.is_dir():
            raise DomainError(
                "WORKSPACE_MANIFEST_MISMATCH", "Workspace metadata directory is unavailable", 409
            )
        try:
            manifest = WorkspaceManifest.model_validate_json(
                _read_text_nofollow(_safe_target(state, "manifest.json"))
            )
        except (OSError, ValueError) as exc:
            raise DomainError(
                "WORKSPACE_NOT_PREPARED", "Task workspace manifest is missing or invalid", 409
            ) from exc
        if manifest.manifest_hash != manifest.computed_hash():
            raise DomainError("WORKSPACE_MANIFEST_MISMATCH", "Workspace manifest hash changed", 409)
        if manifest.task_id != task_id or manifest.workspace_id != registration.workspace_id:
            raise DomainError("WORKSPACE_MANIFEST_MISMATCH", "Workspace owner changed", 409)
        current, _ = _scan(directory, self.limits)
        if not allow_unreconciled and _tree_hash(current) != manifest.tree_hash:
            raise DomainError(
                "WORKSPACE_MANIFEST_MISMATCH", "Workspace files no longer match the manifest", 409
            )
        return TaskWorkspace(directory, manifest, registration, self.limits)

    def _source_root(self, registration: Registration, source_root: Path | None = None) -> Path:
        candidate = source_root or self._sources.get(registration.workspace_id)
        if candidate is None:
            raise DomainError(
                "WORKSPACE_REGISTRATION_REQUIRED",
                "Local workspace needs the operator-provided source root",
                409,
            )
        path = Path(candidate)
        if path.is_symlink():
            raise DomainError("WORKSPACE_PATH_DENIED", "Local source root is a symlink", 403)
        root = path.resolve()
        if hashlib.sha256(str(root).encode()).hexdigest() != registration.source_root_sha256:
            raise DomainError(
                "WORKSPACE_REGISTRATION_MISMATCH",
                "Local source root does not match the registration",
                403,
            )
        return root

    def _store_baseline_text(self, directory: Path) -> None:
        target_root = directory / ".mgar" / "baseline-files"
        target_root.mkdir(parents=True, exist_ok=True)
        for current, directories, files in os.walk(directory, followlinks=False):
            current_path = Path(current)
            directories[:] = sorted(
                name
                for name in directories
                if not is_workspace_artifact(
                    (current_path / name).relative_to(directory).as_posix()
                )
            )
            for name in files:
                source = current_path / name
                relative = source.relative_to(directory).as_posix()
                if is_workspace_artifact(relative):
                    continue
                try:
                    safe_source = _safe_target(directory, relative)
                except DomainError:
                    continue
                if safe_source.is_symlink() or not safe_source.is_file():
                    continue
                try:
                    data = _read_regular_bytes(directory, relative, self.limits.max_file_bytes)
                    data.decode("utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                destination = target_root.joinpath(*relative.split("/"))
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)

    def _copy_local(self, source: Path, destination: Path) -> list[str]:
        excluded: list[str] = []
        links: list[tuple[str, str]] = []
        total = 0
        copied = 0
        for current, directories, files in os.walk(source, followlinks=False):
            directories[:] = sorted(directories)
            current_path = Path(current)
            for name in list(directories):
                child = current_path / name
                relative = child.relative_to(source).as_posix()
                if child.is_symlink():
                    try:
                        with _open_read_target(source, relative):
                            links.append((relative, os.readlink(child)))
                    except (DomainError, OSError):
                        excluded.append(relative)
                    directories.remove(name)
                elif name == ".git" or (child / ".git").exists():
                    excluded.append(relative)
                    directories.remove(name)
            for name in sorted(files):
                child = current_path / name
                relative = child.relative_to(source).as_posix()
                if is_workspace_artifact(relative):
                    continue
                if child.is_symlink():
                    try:
                        with _open_read_target(source, relative):
                            links.append((relative, os.readlink(child)))
                    except (DomainError, OSError):
                        excluded.append(relative)
                    continue
                if not child.is_file():
                    excluded.append(relative)
                    continue
                data = _read_regular_bytes(source, relative, self.limits.max_file_bytes)
                size = len(data)
                copied += 1
                total += size
                if copied > self.limits.max_files or total > self.limits.max_total_bytes:
                    raise DomainError(
                        "WORKSPACE_LIMIT", "Project exceeds its workspace budget", 413
                    )
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(data)
        for relative, raw in links:
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(raw)
        for relative, _ in links:
            # Revalidate the materialized tree: an excluded submodule or a
            # moving source must never produce an unbound dangling alias.
            with _open_read_target(destination, relative):
                pass
        return sorted(excluded)

    def _dirty_inventory(self, source: Path) -> DirtyInventory:
        """Record staged, unstaged, mixed, renamed and untracked changes.

        The inventory reads HEAD and the index with filter-free plumbing
        commands, then hashes working files directly.  It deliberately does not
        call ``git status``/checkout, so repository hooks, fsmonitor scripts,
        clean/process filters and submodule recursion never run.
        """

        def run(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                _git_command(source, args, hooks=self._hooks),
                capture_output=True,
                env=_git_environment(),
                timeout=120,
                check=False,
            )

        try:
            head_result = run(["ls-tree", "-r", "-z", "HEAD"])
            index_result = run(["ls-files", "-s", "-z"])
            untracked_result = run(["ls-files", "-o", "--exclude-standard", "-z"])
        except (OSError, subprocess.TimeoutExpired):
            return DirtyInventory.build([])
        head: dict[str, tuple[str, str]] = {}
        if head_result.returncode == 0:
            for record in head_result.stdout.split(b"\0"):
                if not record:
                    continue
                meta, separator, path_bytes = record.partition(b"\t")
                if not separator:
                    continue
                fields = meta.decode("ascii", "replace").split()
                if len(fields) < 3:
                    continue
                mode, _kind, blob = fields[0], fields[1], fields[2]
                if mode == "160000":
                    continue
                path = path_bytes.decode("utf-8", "replace")
                if any(part in {".git", ".mgar"} for part in path.split("/")):
                    continue
                head[path] = (mode, blob)
        index: dict[str, tuple[str, str]] = {}
        for record in index_result.stdout.split(b"\0"):
            if not record:
                continue
            meta, separator, path_bytes = record.partition(b"\t")
            if not separator:
                continue
            fields = meta.decode("ascii", "replace").split()
            if len(fields) < 3:
                continue
            mode, blob, stage = fields[0], fields[1], fields[2]
            if stage != "0" or mode == "160000":
                continue
            path = path_bytes.decode("utf-8", "replace")
            if any(part in {".git", ".mgar"} for part in path.split("/")):
                continue
            index[path] = (mode, blob)
        untracked_paths = {
            record.decode("utf-8", "replace")
            for record in untracked_result.stdout.split(b"\0")
            if record
        }
        added = set(index) - set(head)
        deleted = set(head) - set(index)
        renamed: dict[str, str] = {}
        used_deleted: set[str] = set()
        for new_path in sorted(added):
            for old_path in sorted(deleted):
                if old_path in used_deleted:
                    continue
                if head[old_path] == index[new_path]:
                    renamed[new_path] = old_path
                    used_deleted.add(old_path)
                    break

        def worktree(path: str) -> tuple[str, str | None, int, str, str]:
            try:
                target = _safe_target(source, path)
            except DomainError:
                # A symlink in any path component must never be followed for a
                # dirty-inventory read, even when the final file is regular.
                return "typechange", None, 0, "120000", ""
            if target.is_symlink():
                return "typechange", None, 0, "120000", ""
            if not target.exists():
                return "deleted", None, 0, "", ""
            if not target.is_file():
                return "typechange", None, 0, "", ""
            data = target.read_bytes()
            mode = "100755" if os.access(target, os.X_OK) else "100644"
            return (
                "file",
                hashlib.sha256(data).hexdigest(),
                len(data),
                mode,
                _blob_id(data),
            )

        entries: list[DirtyEntry] = []
        for path in sorted(set(head) | set(index)):
            state, digest, size, worktree_mode, worktree_blob = worktree(path)
            if path in renamed:
                entries.append(
                    DirtyEntry(
                        path=path,
                        status="renamed",
                        sha256=digest,
                        size=size,
                    )
                )
                continue
            if path in added:
                entries.append(DirtyEntry(path=path, status="added", sha256=digest, size=size))
                continue
            if path in deleted:
                # A staged deletion may leave the same path as an untracked
                # working file (git rm --cached). Record both facts instead of
                # hiding the dirty state; the file content is still copied.
                entries.append(DirtyEntry(path=path, status="deleted"))
                continue
            staged = head[path] != index[path]
            unstaged = (
                state == "deleted"
                or state == "typechange"
                or worktree_blob != index[path][1]
                or worktree_mode != index[path][0]
            )
            if not staged and not unstaged:
                continue
            if state == "deleted":
                status = "deleted"
                digest = None
                size = 0
            elif state == "typechange":
                status = "typechange"
            else:
                status = "modified"
            entries.append(
                DirtyEntry(
                    path=path,
                    status=status,
                    sha256=digest,
                    size=size,
                )
            )
        for path in sorted(untracked_paths):
            if path in index or path in renamed:
                continue
            if path in head and path not in deleted:
                continue
            if any(part in {".git", ".mgar"} for part in path.split("/")):
                continue
            try:
                target = _safe_target(source, path)
            except DomainError:
                entries.append(DirtyEntry(path=path, status="typechange"))
                continue
            if target.is_symlink():
                entries.append(DirtyEntry(path=path, status="typechange"))
                continue
            if not target.is_file():
                continue
            data = target.read_bytes()
            entries.append(
                DirtyEntry(
                    path=path,
                    status="untracked",
                    sha256=hashlib.sha256(data).hexdigest(),
                    size=len(data),
                )
            )
        return DirtyInventory.build(entries)


class TaskWorkspace:
    """One isolated task copy with read/search/status/diff/edit/apply-back."""

    def __init__(
        self,
        root: Path,
        manifest: WorkspaceManifest,
        registration: Registration,
        limits: WorkspaceLimits,
    ) -> None:
        self.root = Path(root).resolve()
        self.manifest = manifest
        self.registration = registration
        self.limits = limits
        self._baseline = self._load_baseline()

    def _load_baseline(self) -> dict[str, str]:
        path = _safe_target(self._metadata_root(), "baseline.json")
        try:
            payload = json.loads(_read_text_nofollow(path))
            raw = payload["files"]
            if not isinstance(raw, dict):
                raise ValueError("baseline files is not an object")
            baseline = {str(key): str(value) for key, value in raw.items()}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise DomainError(
                "WORKSPACE_MANIFEST_MISMATCH",
                "Workspace baseline is missing or invalid",
                409,
            ) from exc
        if digest(baseline) != self.manifest.baseline_hash:
            raise DomainError(
                "WORKSPACE_MANIFEST_MISMATCH",
                "Workspace baseline hash no longer matches the manifest",
                409,
            )
        return baseline

    def _persist_manifest(self) -> None:
        metadata = self._metadata_root()
        _safe_target(metadata, "manifest.json")
        _write_json_atomic(metadata, "manifest.json", self.manifest.model_dump(mode="json"))

    def _metadata_root(self) -> Path:
        path = self.root / ".mgar"
        if path.is_symlink() or not path.is_dir():
            raise DomainError(
                "WORKSPACE_MANIFEST_MISMATCH",
                "Workspace metadata directory is unavailable",
                409,
            )
        return path

    # -- read tools -----------------------------------------------------

    def snapshot(self) -> WorkspaceSnapshot:
        files: dict[str, str] = {}
        hashes = _scan(self.root, self.limits)[0]
        for relative in sorted(hashes):
            if hashes[relative].startswith("symlink:"):
                continue
            try:
                data = _read_regular_bytes(self.root, relative, self.limits.max_file_bytes)
                if hashlib.sha256(data).hexdigest() != hashes[relative]:
                    raise DomainError("WORKSPACE_STALE", "Workspace changed during snapshot", 409)
                files[relative] = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
        return WorkspaceSnapshot(
            workspace_id=self.manifest.workspace_id,
            tree_hash=_tree_hash(hashes),
            files=files,
        )

    def resolve_read_path(self, path: str) -> str:
        with _open_read_target(self.root, _check_relative(path)) as (_, canonical):
            return canonical

    def read(
        self, path: str, *, authorize: Callable[[str], None] | None = None,
        follow_symlinks: bool = True, prefix_bytes: int | None = None,
    ) -> str:
        relative = _check_relative(path)
        try:
            with _open_read_target(
                self.root, relative, authorize=authorize, follow_symlinks=follow_symlinks,
            ) as (fd, _):
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise FileNotFoundError(relative)
                if os.fstat(fd).st_size > self.limits.max_file_bytes:
                    raise DomainError("WORKSPACE_LIMIT", "Workspace file exceeds byte budget", 413)
                if prefix_bytes is not None:
                    import codecs

                    with os.fdopen(os.dup(fd), "rb", buffering=0) as prefix:
                        return codecs.getincrementaldecoder("utf-8")().decode(
                            prefix.read(min(prefix_bytes, self.limits.max_file_bytes)), final=False,
                        )
                with os.fdopen(os.dup(fd), "rb") as handle:
                    data = handle.read(self.limits.max_file_bytes + 1)
                    if len(data) > self.limits.max_file_bytes:
                        raise DomainError("WORKSPACE_LIMIT", "Workspace file grew past budget", 413)
                    return data.decode("utf-8")
        except FileNotFoundError as exc:
            raise DomainError(
                "WORKSPACE_FILE_NOT_FOUND", "Workspace file was not found", 404
            ) from exc
        except UnicodeDecodeError as exc:
            raise DomainError("WORKSPACE_BINARY", "Workspace file is not UTF-8 text", 415) from exc

    def list_dir(
        self, path: str = "", *, authorize: Callable[[str], None] | None = None
    ) -> tuple[str, ...]:
        relative = _check_relative(path) if path not in {"", "."} else ""
        try:
            with _open_read_target(self.root, relative, authorize=authorize) as (fd, _):
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise FileNotFoundError(relative)
                return tuple(sorted(os.listdir(fd)))
        except FileNotFoundError as exc:
            raise DomainError(
                "WORKSPACE_DIR_NOT_FOUND", "Workspace directory was not found", 404
            ) from exc

    def search(
        self,
        query: str,
        *,
        path: str = "",
        limit: int = 100,
        authorize: Callable[[str], None] | None = None,
    ) -> list[dict[str, Any]]:
        if not query:
            raise DomainError("WORKSPACE_SEARCH_EMPTY", "Search query is empty", 422)
        if not 1 <= limit <= 1000:
            raise DomainError("WORKSPACE_SEARCH_LIMIT", "Search limit must be 1..1000", 422)
        relative = _check_relative(path) if path not in {"", "."} else ""
        try:
            with _open_read_target(self.root, relative, authorize=authorize) as (fd, canonical):
                single_file = stat.S_ISREG(os.fstat(fd).st_mode)
        except FileNotFoundError as exc:
            raise DomainError("WORKSPACE_FILE_NOT_FOUND", "Search path was not found", 404) from exc
        base = self.root / canonical
        matches: list[dict[str, Any]] = []
        walk: Iterator[tuple[str, list[str], list[str]]] = (
            iter([(str(base.parent), [], [base.name])])
            if single_file
            else os.walk(base, followlinks=False)
        )
        for current, directories, files in walk:
            directories[:] = sorted(
                name
                for name in directories
                if not is_workspace_artifact((Path(current) / name).relative_to(base).as_posix())
                and not (Path(current) / name).is_symlink()
            )
            for name in sorted(files):
                if len(matches) >= limit:
                    return matches
                target = Path(current) / name
                item = target.relative_to(self.root).as_posix()
                if is_workspace_artifact(item):
                    continue
                try:
                    text = self.read(item, authorize=authorize)
                except (DomainError, OSError):
                    if single_file:
                        raise
                    continue
                for number, line in enumerate(text.splitlines(), start=1):
                    if query in line:
                        matches.append(
                            {
                                "path": item,
                                "line": number,
                                "text": line[:400],
                            }
                        )
                        if len(matches) >= limit:
                            return matches
        return matches

    def status(self) -> list[dict[str, str]]:
        current, _ = _scan(self.root, self.limits)
        result: list[dict[str, str]] = []
        for path in sorted(set(self._baseline) | set(current)):
            before = self._baseline.get(path)
            after = current.get(path)
            if before == after:
                continue
            result.append(
                {
                    "path": path,
                    "status": "added"
                    if before is None
                    else "deleted"
                    if after is None
                    else "modified",
                }
            )
        return result

    def diff(self, path: str = "") -> str:
        relative = _check_relative(path) if path not in {"", "."} else ""
        current, _ = _scan(self.root, self.limits)
        baseline_files = self._metadata_root() / "baseline-files"
        parts: list[str] = []
        for item in sorted(self._baseline.keys() | current.keys()):
            old, new = self._baseline.get(item), current.get(item)
            if old == new:
                continue
            if relative and item != relative and not item.startswith(relative + "/"):
                continue
            before = self._patch_text(baseline_files, item, old)
            after = self._patch_text(self.root, item, new)
            left, right = _patch_filename(f"a/{item}"), _patch_filename(f"b/{item}")
            parts.append(f"diff --git {left} {right}\n")
            if old is None:
                parts.append("new file mode 100644\n")
                left = "/dev/null"
            if new is None:
                parts.append("deleted file mode 100644\n")
                right = "/dev/null"
            # Patch records are LF-delimited. Preserve CR, Unicode line separators
            # and an unterminated last line as literal file content.
            for line in difflib.unified_diff(
                io.StringIO(before, newline="\n").readlines(),
                io.StringIO(after, newline="\n").readlines(),
                fromfile=left, tofile=right,
            ):
                parts.append(line)
                if not line.endswith("\n"):
                    parts.append("\n\\ No newline at end of file\n")
        return "".join(parts)

    def _patch_text(self, root: Path, path: str, expected: str | None) -> str:
        if expected is None:
            return ""
        if ".env" in path.lower().split("/"):
            raise DomainError("WORKSPACE_PATH_DENIED", "Protected environment path", 403)
        if expected.startswith("symlink:"):
            raise DomainError("WORKSPACE_PATCH_UNSUPPORTED", "Cannot export a symlink change", 409)
        try:
            data = _read_regular_bytes(root, path, self.limits.max_file_bytes)
            if hashlib.sha256(data).hexdigest() != expected:
                raise DomainError("WORKSPACE_STALE", "Patch bytes differ from their tree", 409)
            if b"\x00" in data:
                raise DomainError("WORKSPACE_PATCH_UNSUPPORTED", "Cannot export binary data", 409)
            return data.decode("utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            raise DomainError(
                "WORKSPACE_PATCH_UNSUPPORTED", "Exact UTF-8 patch content is unavailable", 409
            ) from exc

    # -- edit and apply back --------------------------------------------

    def resolve_edit_path(self, path: str) -> str:
        """Resolve the same no-symlink target used by journalled edits."""
        return _safe_target(self.root, _check_relative(path)).relative_to(self.root).as_posix()

    def prepare_recovery_edit(
        self,
        edits: Sequence[WorkspaceEdit],
        *,
        expected_tree: str,
        artifacts: ArtifactStore,
        strict_manifest: bool = True,
    ) -> dict[str, Any]:
        """Build immutable pre/post images before a caller journals edit intent.

        The caller holds the workspace directory lock and Engine epoch fence.
        No task file or manifest is changed by this method.
        """
        current, _ = _scan(self.root, self.limits)
        if _tree_hash(current) != expected_tree:
            code = (
                "PATCH_STALE"
                if any(edit.replacements is not None for edit in edits)
                else "WORKSPACE_STALE"
            )
            raise DomainError(code, "Workspace tree changed before the edit", 409)
        check_output_budget(
            edits,
            max_output_bytes=self.limits.max_output_bytes,
            max_replacements=self.limits.max_replacements,
        )
        images: dict[str, Any] = {}
        after = dict(current)
        for edit in edits:
            relative = self.resolve_edit_path(edit.path)
            if relative in images:
                raise DomainError("WORKSPACE_EDIT_DUPLICATED", "Duplicate edit for one path", 422)
            target = self.root / relative
            if edit.create:
                if target.exists():
                    raise DomainError("WORKSPACE_EDIT_STALE", "New file target already exists", 409)
                before_bytes = None
                after_bytes = (edit.content or "").encode("utf-8")
            elif not target.is_file():
                raise DomainError("WORKSPACE_FILE_NOT_FOUND", "Edit target does not exist", 404)
            else:
                before_bytes = _read_regular_bytes(self.root, relative, self.limits.max_file_bytes)
                if hashlib.sha256(before_bytes).hexdigest() != edit.expected_sha256:
                    code = (
                        "PATCH_STALE" if edit.replacements is not None else "WORKSPACE_EDIT_STALE"
                    )
                    raise DomainError(code, "Edit pre-image hash does not match", 409)
                after_bytes = staged_content(edit, before_bytes.decode("utf-8")).encode("utf-8")
            images[relative] = {
                "before": artifacts.put(before_bytes) if before_bytes is not None else None,
                "after": artifacts.put(after_bytes),
                "mode": target.stat().st_mode & 0o777 if before_bytes is not None else 0o644,
            }
            after[relative] = hashlib.sha256(after_bytes).hexdigest()
        if strict_manifest and self.manifest.tree_hash != expected_tree:
            raise DomainError("WORKSPACE_STALE", "Manifest requires reconciliation", 409)
        return {
            "schema": "harness-edit-intent-v1",
            "task_id": self.manifest.task_id,
            "workspace_id": self.manifest.workspace_id,
            "before_files": current,
            "after_files": after,
            "before_tree": expected_tree,
            "after_tree": _tree_hash(after),
            "images": images,
        }

    def apply_recovery_edit(
        self,
        intent: Mapping[str, Any],
        *,
        artifacts: ArtifactStore,
        fault_hook: Callable[[str], None] | None = None,
        strict_manifest: bool = True,
    ) -> WorkspaceSnapshot:
        """Finish a journalled edit only from exact, verified pre/post images.

        A mixed tree after interruption is safe to finish only when every edited
        file has one of its two recorded hashes and all other files are unchanged.
        An unrelated change fails closed; the manifest is never silently resigned.
        """
        if (
            intent.get("schema") != "harness-edit-intent-v1"
            or intent.get("task_id") != self.manifest.task_id
            or intent.get("workspace_id") != self.manifest.workspace_id
        ):
            raise DomainError("RECOVERY_EDIT_CONFLICT", "Edit intent owner is invalid", 409)
        before = dict(intent["before_files"])
        after = dict(intent["after_files"])
        images = dict(intent["images"])
        if (
            _tree_hash(before) != intent["before_tree"]
            or _tree_hash(after) != intent["after_tree"]
            or (
                strict_manifest
                and self.manifest.tree_hash
                not in {
                    intent["before_tree"],
                    intent["after_tree"],
                }
            )
        ):
            raise DomainError("RECOVERY_EDIT_CONFLICT", "Edit intent tree is invalid", 409)
        current, _ = _scan(self.root, self.limits)
        new_paths = {path for path, image in images.items() if image["before"] is None}
        if (
            set(after) != set(before) | new_paths
            or set(current) - set(after)
            or set(before) - set(current)
        ):
            raise DomainError("RECOVERY_EDIT_CONFLICT", "Workspace file inventory changed", 409)
        staged: dict[str, bytes] = {}
        for relative in after:
            if relative in images:
                image = images[relative]
                if (
                    before.get(relative) != image["before"]
                    or after[relative] != image["after"]
                    or current.get(relative) not in {image["before"], image["after"]}
                ):
                    raise DomainError("RECOVERY_EDIT_CONFLICT", "Edit image changed", 409)
                # Read and verify both images before the first mutation.
                if image["before"] is not None:
                    artifacts.read(image["before"])
                staged[relative] = artifacts.read(image["after"])
            elif current[relative] != before[relative] or after[relative] != before[relative]:
                raise DomainError("RECOVERY_EDIT_CONFLICT", "Unrelated workspace change", 409)
        if set(images) != set(staged):
            raise DomainError("RECOVERY_EDIT_CONFLICT", "Invalid edit path inventory", 409)
        for relative, content in staged.items():
            if current.get(relative) == after[relative]:
                continue
            target = _safe_target(self.root, _check_relative(relative))
            with _open_write_parent(self.root, relative, create=relative in new_paths) as parent_fd:
                if relative in new_paths:
                    try:
                        os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise DomainError(
                            "RECOVERY_EDIT_CONFLICT", "New file path is occupied", 409
                        )
                descriptor, temporary = tempfile.mkstemp(prefix=".edit-", dir=self._metadata_root())
                try:
                    with os.fdopen(descriptor, "wb") as stream:
                        stream.write(content)
                        stream.flush()
                        os.fchmod(stream.fileno(), images[relative]["mode"])
                        os.fsync(stream.fileno())
                    if fault_hook is not None:
                        fault_hook("edit.before_file_replace:" + relative)
                    os.replace(temporary, target.name, dst_dir_fd=parent_fd)
                    os.fsync(parent_fd)
                    if fault_hook is not None:
                        fault_hook("edit.after_file_replace:" + relative)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
        actual, _ = _scan(self.root, self.limits)
        if actual != after:
            raise DomainError("RECOVERY_EDIT_CONFLICT", "Edit post-image did not persist", 409)
        updated = self.manifest.model_copy(
            update={"tree_hash": intent["after_tree"], "manifest_hash": ""}
        )
        self.manifest = updated.model_copy(update={"manifest_hash": updated.computed_hash()})
        self._persist_manifest()
        return self.snapshot()

    def apply(self, edits: Sequence[WorkspaceEdit], *, expected_tree: str) -> WorkspaceSnapshot:
        # H11 callers journal the prepared intent through RecoveryIO.  The
        # compatibility entry still shares the same cross-process lock and
        # durable, atomic file replacement path.
        with _source_lock(self.root):
            artifacts = ArtifactStore(self._metadata_root() / "edit-cas")
            intent = self.prepare_recovery_edit(
                edits,
                expected_tree=expected_tree,
                artifacts=artifacts,
                strict_manifest=False,
            )
            return self.apply_recovery_edit(intent, artifacts=artifacts, strict_manifest=False)

    def apply_back(
        self,
        target_root: Path,
        expected_preimages: Mapping[str, str | None],
        *,
        require_verified_tree: bool = False,
    ) -> ApplyReceipt:
        target = Path(target_root)
        if target.is_symlink():
            raise DomainError("WORKSPACE_PATH_DENIED", "Apply-back target is a symlink", 403)
        target = target.resolve()
        if self.registration.kind != "local":
            raise DomainError(
                "WORKSPACE_APPLY_DENIED", "Only local projects can be applied back", 403
            )
        source_root = _registered_root(target, self.registration)
        self._baseline = self._load_baseline()
        changes = self.status()
        conflicts: list[ApplyConflict] = []
        prepared: list[tuple[str, str]] = []
        for change in changes:
            relative = change["path"]
            expected = expected_preimages.get(relative, "__missing__")
            current_path = _safe_target(source_root, relative)
            actual = _source_sha(current_path)
            if relative not in expected_preimages:
                conflicts.append(
                    ApplyConflict(
                        path=relative,
                        reason="missing",
                        expected_sha256=None,
                        actual_sha256=actual,
                    )
                )
                continue
            if expected != self._baseline.get(relative):
                conflicts.append(
                    ApplyConflict(
                        path=relative,
                        reason="stale_workspace",
                        expected_sha256=expected,
                        actual_sha256=actual,
                    )
                )
                continue
            if actual != expected:
                conflicts.append(
                    ApplyConflict(
                        path=relative,
                        reason="stale",
                        expected_sha256=expected,
                        actual_sha256=actual,
                    )
                )
                continue
            prepared.append((relative, change["status"]))
        if conflicts:
            return self._receipt(
                "conflict", [], conflicts, _tree_hash(_scan(self.root, self.limits)[0])
            )

        # Existing files are opened before the critical section so the actual
        # write entry remains observable; the content is revalidated under a
        # cross-process lock on the source directory and no truncation happens
        # until every change still matches its pre-image.
        opened: dict[str, tuple[int, int]] = {}
        try:
            for relative, change_status in prepared:
                if change_status != "modified":
                    continue
                destination = _safe_target(source_root, relative)
                try:
                    writer = os.open(
                        destination,
                        os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
                    )
                except FileNotFoundError:
                    conflicts.append(
                        ApplyConflict(
                            path=relative,
                            reason="stale",
                            expected_sha256=expected_preimages[relative],
                            actual_sha256=None,
                        )
                    )
                    continue
                reader = os.open(
                    destination,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                )
                opened[relative] = (writer, reader)
            if conflicts:
                return self._receipt(
                    "conflict", [], conflicts, _tree_hash(_scan(self.root, self.limits)[0])
                )
            with _source_lock(source_root):
                excluded = frozenset(self.manifest.excluded)
                if require_verified_tree:
                    source_tree = _tree_hash(_scan(
                        source_root, self.limits, excluded_paths=excluded,
                    )[0])
                    if source_tree != self.manifest.baseline_hash:
                        conflict = ApplyConflict(
                            path=".", reason="stale", expected_sha256=self.manifest.baseline_hash,
                            actual_sha256=source_tree,
                        )
                        return self._receipt("conflict", [], [conflict], source_tree)
                for relative, change_status in prepared:
                    expected = expected_preimages[relative]
                    current_path = _safe_target(source_root, relative)
                    if change_status == "modified":
                        writer, reader = opened[relative]
                        held = os.fstat(reader)
                        named = os.lstat(current_path)
                        writer_stat = os.fstat(writer)
                        if (
                            held.st_dev,
                            held.st_ino,
                        ) != (named.st_dev, named.st_ino) or (
                            writer_stat.st_dev,
                            writer_stat.st_ino,
                        ) != (named.st_dev, named.st_ino):
                            actual = None
                        else:
                            actual = hashlib.sha256(os.pread(reader, held.st_size, 0)).hexdigest()
                    else:
                        actual = _source_sha(current_path)
                    if actual != expected:
                        conflicts.append(
                            ApplyConflict(
                                path=relative,
                                reason="stale",
                                expected_sha256=expected,
                                actual_sha256=actual,
                            )
                        )
                if conflicts:
                    return self._receipt(
                        "conflict",
                        [],
                        conflicts,
                        _tree_hash(_scan(self.root, self.limits)[0]),
                    )
                applied: list[str] = []
                for relative, change_status in prepared:
                    destination = _safe_target(source_root, relative)
                    source = self.root.joinpath(*relative.split("/"))
                    if change_status == "modified":
                        writer, _reader = opened[relative]
                        payload = source.read_bytes()
                        os.ftruncate(writer, 0)
                        os.lseek(writer, 0, os.SEEK_SET)
                        os.write(writer, payload)
                    elif change_status == "added":
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination = _safe_target(source_root, relative)
                        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                        descriptor = os.open(destination, flags, 0o644)
                        try:
                            os.write(descriptor, source.read_bytes())
                        finally:
                            os.close(descriptor)
                    else:
                        destination.unlink(missing_ok=True)
                    applied.append(relative)
                final_tree = self.tree_hash()
                if require_verified_tree:
                    actual_tree = _tree_hash(_scan(
                        source_root, self.limits, excluded_paths=excluded,
                    )[0])
                    if actual_tree != final_tree:
                        raise DomainError(
                            "WORKSPACE_APPLY_UNKNOWN", "写入后项目树与验收树不同。", 409
                        )
                return self._receipt(
                    "applied", applied, [], final_tree,
                    tree_before=self.manifest.baseline_hash if require_verified_tree else None,
                )
        finally:
            for writer, reader in opened.values():
                for descriptor in (writer, reader):
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass

    def _receipt(
        self,
        status: Literal["applied", "conflict"],
        applied: list[str],
        conflicts: list[ApplyConflict],
        tree: str,
        *,
        tree_before: str | None = None,
    ) -> ApplyReceipt:
        payload = ApplyReceipt(
            workspace_id=self.manifest.workspace_id,
            task_id=self.manifest.task_id,
            status=status,
            applied=sorted(applied),
            conflicts=conflicts,
            tree_before=tree_before or self.manifest.tree_hash,
            tree_after=tree,
            receipt_hash="",
        )
        return payload.model_copy(update={"receipt_hash": payload.computed_hash()})

    def tree_hash(self) -> str:
        return _tree_hash(_scan(self.root, self.limits)[0])


class WorkspaceToolRegistry:
    """H03 read/search/status/diff/edit tools over one isolated task workspace."""

    def __init__(self, workspace: TaskWorkspace) -> None:
        self.workspace = workspace

    def specs(self) -> Sequence[ToolSpec]:
        path = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
        return (
            ToolSpec(
                name="read_file",
                description="Read one UTF-8 file.",
                input_schema=path,
                capability="read",
            ),
            ToolSpec(
                name="list_dir",
                description="List one directory.",
                input_schema=path,
                capability="read",
            ),
            ToolSpec(
                name="search_files",
                description="Literal text search inside the workspace.",
                input_schema={
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "query": {"type": "string"}},
                    "required": ["path", "query"],
                },
                capability="read",
            ),
            ToolSpec(
                name="git_status",
                description="Workspace change status.",
                input_schema=path,
                capability="read",
            ),
            ToolSpec(
                name="git_diff",
                description="Unified diff against the task baseline.",
                input_schema=path,
                capability="read",
            ),
            ToolSpec(
                name="apply_edits",
                description=(
                    "Apply versioned edits after the expected tree hash. Each edit carries "
                    "either full content or hash-pinned replacements. For a small change in a "
                    "large file prefer replacements: old_text, new_text and optional occurrence. "
                    "old_sha256 is optional; when given it must be the sha256 of old_text. "
                    "expected_sha256 is the sha256 of the current file content reported by "
                    "read_file. Rewriting the whole file with content is still supported."
                    " For a new file set create=true, expected_sha256=null and full content; "
                    "the path must not exist."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "edits": {
                            "type": "array",
                            "minItems": 1,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "path": {"type": "string"},
                                    "expected_sha256": {
                                        "type": ["string", "null"],
                                        "pattern": "^[a-f0-9]{64}$",
                                    },
                                    "create": {"type": "boolean"},
                                    "content": {"type": "string"},
                                    "replacements": {
                                        "type": "array",
                                        "minItems": 1,
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "old_text": {"type": "string"},
                                                "old_sha256": {
                                                    "type": "string",
                                                    "pattern": "^[a-f0-9]{64}$",
                                                },
                                                "new_text": {"type": "string"},
                                                "occurrence": {
                                                    "type": "integer",
                                                    "minimum": 1,
                                                },
                                            },
                                            "required": ["old_text", "new_text"],
                                        },
                                    },
                                },
                                "required": ["path", "expected_sha256"],
                            },
                        },
                        "expected_tree": {"type": "string"},
                    },
                    "required": ["edits", "expected_tree"],
                },
                capability="write",
            ),
        )

    def invoke(
        self,
        call: HarnessToolCall,
        context: ToolContext,
        cancellation: CancellationToken,
        *,
        authorize: Callable[[str], None] | None = None,
    ) -> HarnessToolResult:
        try:
            cancellation.ensure_active()
            path = call.arguments.get("path", "")
            if not isinstance(path, str):
                raise DomainError("HARNESS_TOOL_ARGUMENT", "path must be a string", 422)

            def authorize_read(relative: str) -> None:
                if not context.grant.can_read(relative):
                    raise DomainError("HARNESS_READ_DENIED", "Read is outside the grant", 403)
                if authorize is not None:
                    authorize(relative)

            if call.name == "read_file":
                authorize_read(path)
                return self._ok(
                    call, self.workspace.read(path, authorize=authorize_read), {"path": path}
                )
            if call.name == "list_dir":
                authorize_read(path)
                entries = list(self.workspace.list_dir(path, authorize=authorize_read))
                return self._ok(call, "\n".join(entries), {"path": path, "entries": entries})
            if call.name == "search_files":
                query = call.arguments.get("query")
                if not isinstance(query, str):
                    raise DomainError("HARNESS_TOOL_ARGUMENT", "query must be a string", 422)
                authorize_read(path)
                matches = self.workspace.search(query, path=path, authorize=authorize_read)
                return self._ok(call, json.dumps(matches, ensure_ascii=False), {"matches": matches})
            if call.name == "git_status":
                status_rows = self.workspace.status()
                return self._ok(
                    call,
                    json.dumps(status_rows, ensure_ascii=False),
                    {"status": status_rows},
                )
            if call.name == "git_diff":
                return self._ok(call, self.workspace.diff(path), {"path": path})
            if call.name == "apply_edits":
                raw = call.arguments.get("edits")
                expected_tree = call.arguments.get("expected_tree")
                if not isinstance(raw, list) or not isinstance(expected_tree, str):
                    raise DomainError("HARNESS_TOOL_ARGUMENT", "Invalid edit arguments", 422)
                edits = [WorkspaceEdit.model_validate(item) for item in raw]
                for edit in edits:
                    if not context.grant.can_write(edit.path):
                        raise DomainError("HARNESS_WRITE_DENIED", "Write is outside the grant", 403)
                snapshot = self.workspace.apply(edits, expected_tree=expected_tree)
                from mgar_v3.harness.code_diagnostics import edit_diagnostics

                diagnostics = edit_diagnostics(snapshot.files, (edit.path for edit in edits))
                return self._ok(
                    call,
                    "edits applied" + (
                        "\nAdvisory static diagnostics (not test results):\n"
                        + json.dumps(diagnostics, ensure_ascii=False) if diagnostics else ""
                    ),
                    {
                        **({"diagnostics": diagnostics} if diagnostics else {}),
                        "tree_hash": snapshot.tree_hash,
                        "changes": self.workspace.status(),
                        "protocol": protocol(edits),
                        "output_bytes": output_bytes(edits),
                    },
                )
            return HarnessToolResult(
                call_id=call.call_id,
                status="error",
                code="HARNESS_TOOL_UNKNOWN",
                content="Unknown tool",
            )
        except DomainError as exc:
            tool_status = "denied" if exc.status == 403 else "error"
            return HarnessToolResult(
                call_id=call.call_id,
                status=cast(Any, tool_status),
                code=exc.code,
                content=str(exc),
            )

    @staticmethod
    def _ok(call: HarnessToolCall, content: str, data: dict[str, Any]) -> HarnessToolResult:
        return HarnessToolResult(call_id=call.call_id, status="ok", content=content, data=data)


def _registered_root(target: Path, registration: Registration) -> Path:
    """Reconstruct the registered root from its stored path hash.

    The registration intentionally stores only a hash, so apply-back requires
    the operator-provided target path to hash to the same value.
    """

    actual = hashlib.sha256(str(target).encode()).hexdigest()
    if actual != registration.source_root_sha256:
        raise DomainError(
            "WORKSPACE_APPLY_DENIED", "Apply-back target is not the registered project", 403
        )
    return target
