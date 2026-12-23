"""`bin/`の短い利用者向けコマンドを、実際のファイルとリポジトリで検証する。  pyfltr: allow-comment"""

import os
import pathlib
import shutil
import subprocess
import sys

import pytest
from agent_toolkit._testing import git_repository

_BIN = pathlib.Path(__file__).resolve().parent
_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="BashのコマンドはLinuxで検証する")


def _run(name: str, *arguments: str, cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_BIN / name), *arguments],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env=os.environ | {"PATH": f"{cwd / 'stubs'}{os.pathsep}{os.environ['PATH']}"},
    )


def _stub(directory: pathlib.Path, name: str, exit_code: int = 0) -> None:
    path = directory / "stubs" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@"\nexit {exit_code}\n', encoding="utf-8")
    path.chmod(0o755)


@_POSIX
@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:o/r.git",
        "https://github.com/o/r.git",
        "https://user@github.com/o/r.git",
        "https://user:t@github.com:443/o/r.git",
    ],
)
def test_open_repo_recognizes_host(tmp_path: pathlib.Path, url: str) -> None:
    git_repository.init_repository(tmp_path, origin=url)
    _stub(tmp_path, "gh", 3)
    result = _run("open-repo", "a b", cwd=tmp_path)
    assert (result.returncode, result.stdout) == (3, "browse\na b\n"), result.stderr


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exeの終了コードの挙動を検証する")
def test_open_repo_returns_exit_code_on_windows(tmp_path: pathlib.Path) -> None:
    git_repository.init_repository(tmp_path, origin="https://github.com/o/r.git")
    (tmp_path / "stubs").mkdir()
    # 見つからない名前を受け取ると1で終わる標準のwhere.exeを、失敗するghの代わりに使う。  pyfltr: allow-comment
    shutil.copy2(pathlib.Path(os.environ["SYSTEMROOT"]) / "System32/where.exe", tmp_path / "stubs/gh.exe")
    assert _run("open-repo.cmd", cwd=tmp_path).returncode == 1
