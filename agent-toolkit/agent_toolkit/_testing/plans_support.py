from __future__ import annotations

import os
import pathlib

import pytest

from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._testing import git_repository


@pytest.fixture(autouse=True)
def _isolate_state_directory(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_root))
    monkeypatch.setenv("LOCALAPPDATA", str(state_root))
    monkeypatch.setenv("APPDATA", str(state_root))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", _OWNER_SESSION)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


_OWNER_SESSION = "plans-test-session"


def _init_local_notes(root: pathlib.Path) -> None:
    root.mkdir()
    git_repository.init_repository(root, initial_branch="main")
    git_repository.run_git(root, "config", "user.name", "plans-test")
    git_repository.run_git(root, "config", "user.email", "plans-test@example.invalid")
    git_repository.run_git(root, "config", "core.quotePath", "false")
    git_repository.run_git(root, "commit", "--allow-empty", "-m", "base")


def _init_remote_notes(root: pathlib.Path, remote: pathlib.Path) -> None:
    _init_local_notes(root)
    git_repository.init_bare_repository(remote)
    git_repository.run_git(root, "remote", "add", "origin", str(remote))
    git_repository.run_git(root, "push", "--set-upstream", "origin", "main")


def _clone_notes(remote: pathlib.Path, clone: pathlib.Path) -> None:
    git_repository.run_git(remote.parent, "clone", str(remote), str(clone))
    git_repository.run_git(clone, "config", "user.name", "plans-test-clone")
    git_repository.run_git(clone, "config", "user.email", "plans-test-clone@example.invalid")
    git_repository.run_git(clone, "config", "core.quotePath", "false")


def _preserved_times(path: pathlib.Path) -> tuple[float | None, int]:
    birth = _plan_file._creation_epoch(path)
    return birth, path.stat().st_mtime_ns


def _assert_preserved_times(path: pathlib.Path, expected: tuple[float | None, int]) -> None:
    birth, mtime_ns = expected
    assert path.stat().st_mtime_ns == mtime_ns
    if birth is not None:
        assert _plan_file._creation_epoch(path) == birth


def _set_stable_mtime(path: pathlib.Path) -> tuple[float | None, int]:
    timestamp_ns = 1_700_000_000_123_456_789
    os.utime(path, ns=(timestamp_ns, timestamp_ns))
    return _preserved_times(path)


def _assert_preserved_birth(path: pathlib.Path, expected_birth: float | None) -> None:
    if expected_birth is not None:
        assert _plan_file._creation_epoch(path) == expected_birth


def _create_saved_plan(notes: pathlib.Path, relative: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    main = notes / "plans" / relative
    detail = main.with_name(main.stem + ".detail.md")
    main.parent.mkdir(parents=True)
    main.write_text("# saved main\n", encoding="utf-8")
    detail.write_text("# saved detail\n", encoding="utf-8")
    git_repository.run_git(notes, "add", "plans")
    git_repository.run_git(notes, "commit", "-m", "add saved plan")
    return main, detail


_SERIES_HEAD = "修正系列の開始時のHEAD"


def _assert_guides_series_head_name(text: str) -> None:
    assert f"ci-<{_SERIES_HEAD}" in text
    assert "原因commit" not in text


_PROGRESS_PLAN_TEMPLATE = """# plan

## 進捗ログ（実行時）

| 日時 | 完了した工程 | 結果・特記事項 |
| --- | --- | --- |
{rows}"""


def _write_saved_progress_plan(notes: pathlib.Path, relative: pathlib.Path, rows: str) -> pathlib.Path:
    main = notes / "plans" / relative
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(_PROGRESS_PLAN_TEMPLATE.format(rows=rows), encoding="utf-8")
    return main
