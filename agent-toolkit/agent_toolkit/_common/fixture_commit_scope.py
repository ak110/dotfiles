from __future__ import annotations

import json
import os
import pathlib
import stat
from collections.abc import Mapping
from typing import Final, Literal

import psutil

from agent_toolkit._common import atomic_file, commit_hook_environment, delegated_session, process_identity

SCOPE_ENV = commit_hook_environment.FIXTURE_SCOPE_ENV
_RUN_RECORD = "fixture-commit-run.json"
_INIT_RECORD = "agent-toolkit-fixture-init.json"
REVIEW_HISTORY: Final = "review-history"
type Workspace = Literal["pytest", "review-history"]


def start(directory: pathlib.Path, session_id: str, *, workspace: Workspace = "pytest") -> None:
    owner = process_identity.ProcessIdentity.capture(psutil.Process())
    atomic_file.atomic_write(
        directory / _RUN_RECORD,
        json.dumps({"owner": owner.payload(), "session_id": session_id, "workspace": workspace}),
    )


def end(directory: pathlib.Path) -> None:
    (directory / _RUN_RECORD).unlink(missing_ok=True)


def _active_run(root: pathlib.Path, session_id: str) -> tuple[process_identity.ProcessIdentity, Workspace] | None:
    if not session_id or not root.is_absolute() or root.resolve(strict=True) != root:
        return None
    data = json.loads((root / _RUN_RECORD).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("session_id") != session_id:
        return None
    workspace = data.get("workspace")
    if workspace not in ("pytest", REVIEW_HISTORY):
        return None
    owner = process_identity.ProcessIdentity.parse(data.get("owner"))
    process = psutil.Process(owner.pid)
    if not owner.matches(process) or process.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
        return None
    return owner, workspace


def session(environment: Mapping[str, str]) -> str:
    return delegated_session.current_conversation_session_id(environment) or ""


def process_scope(environment: Mapping[str, str]) -> pathlib.Path | None:
    if not (value := environment.get(SCOPE_ENV)):
        return None
    try:
        root = pathlib.Path(value)
        if run := _active_run(root, session(environment)):
            owner, _ = run
            if any(owner.matches(parent) for parent in process_identity.parents(psutil.Process())):
                return root
    except OSError, ValueError, psutil.Error:
        return None
    return None


def _in_workspace(root: pathlib.Path, workspace: Workspace, worktree: pathlib.Path) -> bool:
    if workspace == REVIEW_HISTORY:
        return worktree == root / REVIEW_HISTORY
    return worktree.is_relative_to(root / "pytest")


def _directory_identity(path: pathlib.Path) -> list[int]:
    data = path.lstat()
    if stat.S_ISLNK(data.st_mode) or not stat.S_ISDIR(data.st_mode) or path.resolve(strict=True) != path:
        raise ValueError("検証用Gitの実体が通常のディレクトリではない")
    return [data.st_dev, data.st_ino]


def observe_initialization(path: pathlib.Path, cwd: pathlib.Path, environment: Mapping[str, str]) -> None:
    try:
        root = process_scope(environment)
        if root is None or path != cwd / ".git":
            return
        run = _active_run(root, session(environment))
        if run is None or not _in_workspace(root, run[1], cwd):
            return
        identity = _directory_identity(path)
        if (path / "objects").exists() or (path / "commondir").exists() or environment.get("GIT_COMMON_DIR"):
            return
        namespace = {"directory": str(path), "identity": identity, "run": str(root)}
        atomic_file.atomic_write(path / _INIT_RECORD, json.dumps(namespace))
    except OSError, ValueError, psutil.Error:
        return


def initialized_repository(
    root: pathlib.Path,
    worktree: pathlib.Path,
    git_dir: pathlib.Path,
    common_dir: pathlib.Path,
    objects: pathlib.Path,
    session_id: str,
    environment: Mapping[str, str],
) -> bool:
    try:
        run = _active_run(root, session_id)
        if run is None or not _in_workspace(root, run[1], worktree):
            return False
        if git_dir != worktree / ".git" or common_dir != git_dir or objects != git_dir / "objects":
            return False
        if environment.get("GIT_ALTERNATE_OBJECT_DIRECTORIES") or environment.get("GIT_OBJECT_DIRECTORY"):
            return False
        if os.path.lexists(objects / "info" / "alternates"):
            return False
        _directory_identity(objects)
        identity = _directory_identity(git_dir)
        recorded = json.loads((git_dir / _INIT_RECORD).read_text(encoding="utf-8"))
        return recorded == {"directory": str(git_dir), "identity": identity, "run": str(root)}
    except OSError, ValueError, psutil.Error:
        return False
