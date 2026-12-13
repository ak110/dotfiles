import io
import os
import pathlib
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_toolkit._common import commit_hook_environment
from agent_toolkit._hooks import git_commit_msg
from agent_toolkit._testing.git_repository import init_bare_repository, init_repository

pytestmark = pytest.mark.windows

_TRAILER = "Co-Authored-By: テスト用モデル <noreply@example.com>"
_BAD = f"件名\n空行のない本文\n\n{_TRAILER}"
_GOOD = f"件名\n\n本文\n\n{_TRAILER}"


@pytest.fixture(name="repo")
def _repo_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    checkout = init_repository(tmp_path / "repo", initial_branch="main", commit_message="基点")
    remote = tmp_path / "remote.git"
    init_bare_repository(remote)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    package = pathlib.Path(git_commit_msg.__file__).resolve().parents[2]
    runner = shlex.quote(sys.executable.replace("\\", "/"))
    module = shlex.quote(str(pathlib.Path(git_commit_msg.__file__).resolve().as_posix()))
    wrapper = hooks / "pre-push"
    wrapper.write_text(
        f'#!/bin/sh\nexec {runner} {module} {shlex.quote(hooks.as_posix())} pre-push "$PWD" "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv(commit_hook_environment.HOOKS_ENV, str(hooks))
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("PYTHONPATH", str(package))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", commit_hook_environment.config_parameter(hooks))
    _git(checkout, "remote", "add", "origin", str(remote))
    return checkout


def _git(repo: pathlib.Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *arguments], cwd=repo, capture_output=True, text=True, check=False, timeout=30)


def _commit(repo: pathlib.Path, message: str) -> str:
    (repo / "message.txt").write_text(message, encoding="utf-8")
    assert _git(repo, "commit", "--quiet", "--allow-empty", "--cleanup=verbatim", "-F", "message.txt").returncode == 0
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _remote_head(repo: pathlib.Path, branch: str = "main") -> str:
    return _git(repo, "ls-remote", "origin", f"refs/heads/{branch}").stdout.split("\t")[0]


def _publish_base(repo: pathlib.Path) -> None:
    assert _git(repo, "push", "--quiet", "-u", "origin", "main").returncode == 0


def test_rejects_agent_commit_with_format_error_until_amended(repo: pathlib.Path) -> None:
    _publish_base(repo)
    published = _remote_head(repo)
    _commit(repo, _BAD)

    rejected = _git(repo, "push", "origin", "main")
    assert rejected.returncode != 0
    assert "pushを拒否した" in rejected.stderr
    assert "git commit --amend" in rejected.stderr
    assert _remote_head(repo) == published
    new_branch = _git(repo, "push", "origin", "main:refs/heads/topic")
    assert new_branch.returncode != 0
    assert not _remote_head(repo, "topic")

    (repo / "message.txt").write_text(_GOOD, encoding="utf-8")
    assert (
        _git(repo, "commit", "--quiet", "--amend", "--allow-empty", "--cleanup=verbatim", "-F", "message.txt").returncode == 0
    )
    assert _git(repo, "push", "origin", "main").returncode == 0
    assert _remote_head(repo) == _git(repo, "rev-parse", "HEAD").stdout.strip()


def test_older_violation_guides_reword(repo: pathlib.Path) -> None:
    _publish_base(repo)
    bad = _commit(repo, _BAD)
    _commit(repo, _GOOD)

    rejected = _git(repo, "push", "origin", "main")

    assert rejected.returncode != 0
    assert f"git rebase -i {bad[:12]}^" in rejected.stderr


@pytest.mark.parametrize("case", ["clean", "published", "delete", "human", "no-tracking", "no-agent-context"])
def test_allows_pushes_outside_the_check(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    if case == "no-tracking":
        _commit(repo, _BAD)
        assert _git(repo, "push", "origin", "main").returncode == 0
        return
    _publish_base(repo)
    if case == "clean":
        _commit(repo, _GOOD)
    elif case == "human":
        _commit(repo, "件名\n空行のない本文")
    elif case == "no-agent-context":
        monkeypatch.delenv(commit_hook_environment.HOOKS_ENV)
        _commit(repo, _BAD)
    elif case == "published":
        assert _git(repo, "push", "--quiet", "--no-verify", "origin", "main:refs/heads/topic").returncode == 0
        _commit(repo, _BAD)
        assert _git(repo, "push", "--quiet", "--no-verify", "origin", "main").returncode == 0
        assert _git(repo, "push", "origin", "main:refs/heads/again").returncode == 0
        return
    elif case == "delete":
        _commit(repo, _BAD)
        assert _git(repo, "push", "--quiet", "--no-verify", "origin", "main:refs/heads/topic").returncode == 0
        assert _git(repo, "push", "origin", ":refs/heads/topic").returncode == 0
        return

    assert _git(repo, "push", "origin", "main").returncode == 0


def test_repository_setting_skips_check_for_imported_published_history(repo: pathlib.Path) -> None:
    """別の場所で公開済みの履歴を取り込むリポジトリは、設定で検査を外してpushできる。pyfltr: allow-comment"""
    _publish_base(repo)
    _commit(repo, _BAD)
    assert _git(repo, "config", "agent-toolkit.pushFormatCheck", "false").returncode == 0

    pushed = _git(repo, "push", "origin", "main")

    assert pushed.returncode == 0, pushed.stderr
    assert "pushFormatCheck" in pushed.stderr
    assert _remote_head(repo) == _git(repo, "rev-parse", "HEAD").stdout.strip()


def test_existing_hook_reading_stdin_does_not_hide_the_violation(repo: pathlib.Path) -> None:
    _publish_base(repo)
    own = repo / ".git" / "hooks" / "pre-push"
    own.write_text("#!/bin/sh\ncat > consumed\n", encoding="utf-8")
    own.chmod(0o755)
    _commit(repo, _BAD)

    rejected = _git(repo, "push", "origin", "main")

    assert rejected.returncode != 0
    assert "pushを拒否した" in rejected.stderr
    assert "refs/heads/main" in (repo / "consumed").read_text(encoding="utf-8")


def test_existing_hook_failure_is_returned_without_check(repo: pathlib.Path) -> None:
    _publish_base(repo)
    own = repo / ".git" / "hooks" / "pre-push"
    own.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    own.chmod(0o755)
    _commit(repo, _GOOD)

    rejected = _git(repo, "push", "origin", "main")

    assert rejected.returncode != 0
    assert "pushを拒否した" not in rejected.stderr


def test_unreadable_range_passes_with_warning(
    repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _publish_base(repo)
    head = _commit(repo, _BAD)
    monkeypatch.chdir(repo)
    original = git_commit_msg._git_text  # noqa: SLF001  # pylint: disable=protected-access

    def fail_rev_list(environment: dict[str, str], *arguments: str) -> str:
        if arguments[0] == "rev-list":
            raise subprocess.CalledProcessError(128, ["git", *arguments])
        return original(environment, *arguments)

    monkeypatch.setattr(git_commit_msg, "_git_text", fail_rev_list)
    refs = f"refs/heads/main {head} refs/heads/main {_remote_head(repo)}\n".encode()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(refs)))
    hooks = pathlib.Path(os.environ[commit_hook_environment.HOOKS_ENV])

    assert git_commit_msg.run_hook("pre-push", ["origin", "unused"], hooks) == 0
    warning = capsys.readouterr().err
    assert "pushするcommitの書式を検査できなかった" in warning
    assert "`git push`の結果を確認" in warning and "再度push" not in warning


def test_rejects_agent_commit_with_wi_line_outside_trailers(repo: pathlib.Path) -> None:
    _publish_base(repo)
    published = _remote_head(repo)
    _commit(repo, f"件名\n\n本文\n\nWI: 20261207-014301-001.md\n\n{_TRAILER}")

    rejected = _git(repo, "push", "origin", "main")

    assert rejected.returncode != 0
    assert "`trailer`として読まれない" in rejected.stderr
    assert _remote_head(repo) == published
