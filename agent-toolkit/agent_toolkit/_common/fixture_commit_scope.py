from __future__ import annotations

import json
import os
import pathlib
import stat
from collections.abc import Mapping

import psutil

from agent_toolkit._common import atomic_file, process_identity

SCOPE_ENV = "AGENT_TOOLKIT_FIXTURE_COMMIT_SCOPE"
_RUN_RECORD = "fixture-commit-run.json"
_INIT_RECORD = "agent-toolkit-fixture-init.json"


def start(directory: pathlib.Path, session_id: str) -> None:
    owner = process_identity.ProcessIdentity.capture(psutil.Process())
    atomic_file.atomic_write(directory / _RUN_RECORD, json.dumps({"owner": owner.payload(), "session_id": session_id}))


def end(directory: pathlib.Path) -> None:
    (directory / _RUN_RECORD).unlink(missing_ok=True)


def _run_owner(root: pathlib.Path, session_id: str) -> process_identity.ProcessIdentity | None:
    if not session_id or not root.is_absolute() or root.resolve(strict=True) != root:
        return None
    data = json.loads((root / _RUN_RECORD).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("session_id") != session_id:
        return None
    owner = process_identity.ProcessIdentity.parse(data.get("owner"))
    process = psutil.Process(owner.pid)
    if not owner.matches(process) or process.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
        return None
    return owner


def session(environment: Mapping[str, str]) -> str:
    return environment.get("CLAUDE_CODE_SESSION_ID") or environment.get("CODEX_THREAD_ID", "")


def process_scope(environment: Mapping[str, str]) -> pathlib.Path | None:
    if not (value := environment.get(SCOPE_ENV)):
        return None
    try:
        root = pathlib.Path(value)
        owner = _run_owner(root, session(environment))
        if owner is not None and any(owner.matches(parent) for parent in process_identity.parents(psutil.Process())):
            return root
    except OSError, ValueError, psutil.Error:
        return None
    return None


def _directory_identity(path: pathlib.Path) -> list[int]:
    data = path.lstat()
    if stat.S_ISLNK(data.st_mode) or not stat.S_ISDIR(data.st_mode) or path.resolve(strict=True) != path:
        raise ValueError("検証用Gitの実体が通常のディレクトリではない")
    return [data.st_dev, data.st_ino]


def observe_initialization(path: pathlib.Path, cwd: pathlib.Path, environment: Mapping[str, str]) -> None:
    try:
        root = process_scope(environment)
        if root is None or not cwd.is_relative_to(root / "pytest") or path != cwd / ".git":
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
        if _run_owner(root, session_id) is None or not worktree.is_relative_to(root / "pytest"):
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
