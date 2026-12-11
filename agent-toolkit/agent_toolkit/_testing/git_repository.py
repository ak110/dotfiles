"""テストが使うGitリポジトリの作成とGitコマンドの実行を提供する。

commitの作者とGitのglobal・system設定の隔離は`isolation.py`が環境変数で与えるため、本モジュールは設定しない。
`git_fakes.py`は`subprocess`の偽装であり、実物のGitリポジトリを作成する本モジュールとは別の責務である。
"""

import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit._git import command as git_command

_TIMEOUT_SECONDS = 60


@pytest.fixture
def leaf_git_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔離した小さいリポジトリのGitを実行し、対象外の子孫列挙だけを省く。

    hook・外部filter・通信helperを起動しない試験だけが明示的に使う。
    時間上限・終了状態・Git出力と、製品側の変換/再試行処理は保持する。
    子孫回収自体はprocess_treeとGitコマンドの境界試験が担う。
    """

    def launch(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(command, **kwargs)  # noqa: PLW1510  # pylint: disable=subprocess-run-check

    monkeypatch.setattr(git_command, "_launch", launch)  # pylint: disable=protected-access


def run_git(
    repository: pathlib.Path,
    *arguments: str,
    check: bool = True,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=None if env is None else dict(env),
        timeout=_TIMEOUT_SECONDS,
    )


def git_output(repository: pathlib.Path, *arguments: str, env: Mapping[str, str] | None = None) -> str:
    return run_git(repository, *arguments, env=env).stdout.strip()


def init_repository(
    path: pathlib.Path,
    *,
    initial_branch: str | None = None,
    origin: str | None = None,
    files: Mapping[str, str] | None = None,
    commit_message: str | None = None,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path:
    """作業ツリーを持つGitリポジトリを作成して`path`を返す。

    `initial_branch`を省略すると、branch名はGitの`init.defaultBranch`の解決に従う。`origin`はremoteの`origin`へ登録するURLかパス。
    `files`は作業ツリーへ書くファイル（相対パスと本文）。`commit_message`を指定すると、作業ツリーの全ファイルを
    最初のcommitへ記録する（ファイルがない場合は空のcommit）。`env`は最初のcommitの環境（作成日時の指定など）。
    """
    path.mkdir(parents=True, exist_ok=True)
    branch_arguments = () if initial_branch is None else (f"--initial-branch={initial_branch}",)
    run_git(path, "init", "--quiet", *branch_arguments)
    if origin is not None:
        run_git(path, "remote", "add", "origin", origin)
    for relative, content in (files or {}).items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if commit_message is not None:
        commit_all(path, commit_message, env=env)
    return path


def init_bare_repository(path: pathlib.Path, *, initial_branch: str = "main") -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    run_git(path.parent, "init", "--quiet", "--bare", f"--initial-branch={initial_branch}", str(path))
    return path


def commit_all(repository: pathlib.Path, message: str, *, env: Mapping[str, str] | None = None) -> str:
    run_git(repository, "add", "-A", env=env)
    run_git(repository, "commit", "--quiet", "--allow-empty", "-m", message, env=env)
    return git_output(repository, "rev-parse", "HEAD")


def diverging_resolutions(repository: pathlib.Path) -> tuple[str, str]:
    """同じ2つの親を、競合を別々に解消してmergeした2つのcommitを作り、HEADを2つ目にする。

    内容の差は解消（mergeのcommit）だけにある。2つのcommitを作った順に返す。  pyfltr: allow-comment
    """
    base = git_output(repository, "rev-parse", "HEAD")
    run_git(repository, "checkout", "--quiet", "-b", "resolution-one", base)
    (repository / "resolved.txt").write_text("one\n", encoding="utf-8")
    first_parent = commit_all(repository, "feat: 一方")
    run_git(repository, "checkout", "--quiet", "-b", "resolution-two", base)
    (repository / "resolved.txt").write_text("two\n", encoding="utf-8")
    second_parent = commit_all(repository, "feat: 他方")
    merges = []
    for resolution in ("first resolution", "second resolution"):
        run_git(repository, "checkout", "--quiet", "--detach", first_parent)
        run_git(repository, "merge", "--quiet", "--no-ff", "--no-edit", second_parent, check=False)
        (repository / "resolved.txt").write_text(resolution + "\n", encoding="utf-8")
        merges.append(commit_all(repository, f"merge: {resolution}"))
    return merges[0], merges[1]
