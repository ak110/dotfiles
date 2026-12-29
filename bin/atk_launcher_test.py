import json
import os
import pathlib
import shutil
import subprocess
import sys
from collections.abc import Iterator

import pytest
from agent_toolkit._testing import git_repository, subprocess_diagnostics

_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _git(cwd: pathlib.Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-c", "core.hooksPath=", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *arguments],
        cwd=cwd,
        check=True,
        capture_output=True,
        timeout=120,
    )


def _write_child(root: pathlib.Path, name: str, status: int) -> None:
    directory = root / "agent-toolkit" / "scripts"
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "child.py"
    script.write_text(
        "import json, os, sys\n"
        f"print(json.dumps({{'entry': {name!r}, 'cwd': os.getcwd(), 'args': sys.argv[1:]}}))\n"
        f"print('stderr:{name}', file=sys.stderr)\nraise SystemExit({status})\n",
        encoding="utf-8",
    )
    linux = directory / "atk"
    linux.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    linux.chmod(0o755)
    windows = f'@echo off\r\n"{sys.executable}" "{script}" %*\r\nexit /b %ERRORLEVEL%\r\n'
    (directory / "atk.cmd").write_bytes(windows.encode("cp932"))
    (directory / "launch.py").write_text(
        "import pathlib, runpy, sys\n"
        "assert sys.argv[1] == '--prepare-if-missing'\n"
        "assert pathlib.Path(sys.argv[2]) == pathlib.Path(__file__).parents[1] / 'agent_toolkit' / 'atk.py'\n"
        f"sys.argv[1:3] = []\nrunpy.run_path({str(script)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )


_LAUNCHER = os.environ.get("ATK_LAUNCHER_BINARY")
# `atk.cmd`は実物のない実行で確かめるため、実物を渡した実行では`atk.exe`だけを確かめる。 pyfltr: allow-comment(判断の理由)
_ENTRIES = ["atk"] if os.name != "nt" else ["atk.exe"] if _LAUNCHER else ["atk.cmd"]


@pytest.fixture(name="entry", params=_ENTRIES)
def _entry(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(name="repositories")
def _repositories(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, entry: str) -> Iterator[dict[str, pathlib.Path]]:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    main = tmp_path / "main with spaces"
    main.mkdir()
    _git(main, "init", "--quiet")
    (main / "bin").mkdir()
    for name in ("atk", "atk.cmd"):
        shutil.copy2(_ROOT / "bin" / name, main / "bin" / name)
    if _LAUNCHER:
        shutil.copy2(_LAUNCHER, main / "bin" / entry)
    _write_child(main, "installed", 0)
    _git(main, "add", ".")
    _git(main, "commit", "--quiet", "-m", "入口のテスト配置")
    worktree = tmp_path / "worktree with spaces"
    _git(main, "worktree", "add", "--quiet", "--detach", str(worktree))
    _write_child(worktree, "changed", 23)
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "--quiet")
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        yield {"main": main, "worktree": worktree, "other": other, "outside": outside}
    finally:
        _git(main, "worktree", "remove", "--force", str(worktree))


def _decode_output(output: bytes) -> str:
    try:
        return output.decode("utf-8")
    except UnicodeDecodeError:
        return output.decode("cp932")


def _run(entry: pathlib.Path, cwd: pathlib.Path, arguments: list[str]) -> subprocess.CompletedProcess[str]:
    command = (
        f'cmd.exe /d /s /c "{subprocess.list2cmdline([str(entry), *arguments])}"'
        if entry.suffix == ".cmd"
        else [str(entry), *arguments]
    )
    result = subprocess_diagnostics.run_with_timeout_diagnostics(
        command, cwd=cwd, check=False, capture_output=True, timeout=120
    )
    assert isinstance(result.stdout, bytes)
    assert isinstance(result.stderr, bytes)
    return subprocess.CompletedProcess(
        result.args, result.returncode, _decode_output(result.stdout), _decode_output(result.stderr)
    )


@pytest.mark.parametrize(
    "arguments",
    [["review-table", "show"], ["run-script", "plan-check", "--", "value with spaces", "日本語", "-value", "a!b", "100%"]],
)
def test_worktree_and_subdirectory_use_changed_version_and_preserve_results(
    repositories: dict[str, pathlib.Path], entry: str, arguments: list[str]
) -> None:
    worktree = repositories["worktree"]
    subdirectory = worktree / "nested"
    subdirectory.mkdir()
    for cwd in (worktree, subdirectory):
        result = _run(repositories["main"] / "bin" / entry, cwd, arguments)
        assert result.returncode == 23
        assert json.loads(result.stdout) == {"entry": "changed", "cwd": str(cwd), "args": arguments}
        assert result.stderr.strip() == "stderr:changed"


@pytest.mark.parametrize("location", ["main", "other", "outside"])
def test_main_and_unrelated_cwd_use_installed_entry(repositories: dict[str, pathlib.Path], entry: str, location: str) -> None:
    cwd = repositories[location]
    result = _run(repositories["main"] / "bin" / entry, cwd, ["agents", "list"])
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"entry": "installed", "cwd": str(cwd), "args": ["agents", "list"]}
    assert result.stderr.strip() == "stderr:installed"


def test_git_hook_in_unrelated_worktree_uses_installed_entry(
    repositories: dict[str, pathlib.Path], entry: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = repositories["other"]
    linked = tmp_path / "other linked"
    _git(other, "commit", "--allow-empty", "-m", "initial")
    _git(other, "worktree", "add", "--detach", str(linked))
    launcher = repositories["main"] / "bin" / entry
    with monkeypatch.context() as hook:
        hook.setenv("GIT_DIR", git_repository.git_output(linked, "rev-parse", "--absolute-git-dir"))
        result = _run(launcher, linked, ["info"])
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["entry"] == "installed"

        hook.setenv("GIT_WORK_TREE", str(linked))
        hook.setenv("GIT_COMMON_DIR", str(other / ".git"))
        result = _run(launcher, repositories["worktree"], ["info"])
        assert result.returncode == 23, result.stderr
        assert json.loads(result.stdout)["entry"] == "changed"


def test_missing_worktree_entry_fails_without_using_installed_success(
    repositories: dict[str, pathlib.Path], entry: str
) -> None:
    worktree = repositories["worktree"]
    (worktree / "agent-toolkit" / "scripts" / ("launch.py" if _LAUNCHER else entry)).unlink()
    result = _run(repositories["main"] / "bin" / entry, worktree, ["agents", "list"])
    assert result.returncode == 127
    assert not result.stdout
    assert "atkの起動先がありません" in result.stderr
    assert "次の操作:" in result.stderr


# test-copy-contract: cmd.exeが解釈する配布バッチのCP932/CRLFという公開ファイル形式を保つ。
@pytest.mark.skipif(_LAUNCHER is not None, reason="実物を渡さない実行で確かめる")
def test_windows_entry_preserves_batch_encoding() -> None:
    content = (_ROOT / "bin" / "atk.cmd").read_bytes()
    assert content.decode("cp932").startswith("@echo off\r\n")
    assert b"\n" not in content.replace(b"\r\n", b"")
