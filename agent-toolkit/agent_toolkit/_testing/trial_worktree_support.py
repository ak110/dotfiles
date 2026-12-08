import os
import pathlib
import shlex
import time

import pytest

from agent_toolkit._atk import lane_activity, trial_worktree
from agent_toolkit._atk.managed_temp import paths, sweep_lock, trial_registry
from agent_toolkit._common import process_identity
from agent_toolkit._git import worktrees
from agent_toolkit._testing import git_repository


@pytest.fixture(autouse=True, name="scan_processes")
def scan_processes_fixture(monkeypatch: pytest.MonkeyPatch):
    original = lane_activity._external_process_paths  # pylint: disable=protected-access
    monkeypatch.setattr(lane_activity, "_external_process_paths", lambda **_kwargs: iter(()))
    return original


@pytest.fixture(name="repo")
def repo_fixture(tmp_path: pathlib.Path) -> pathlib.Path:
    return git_repository.init_repository(
        tmp_path / "repo",
        initial_branch="main",
        files={"tracked.txt": "initial\n", ".gitignore": "*.ignored\n"},
        commit_message="initial",
    )


def target(name: str = "trial") -> pathlib.Path:
    return paths.temp_root() / name


def retry() -> list[trial_worktree.Result]:
    root, state = paths.temp_root(), paths.state_root()
    with sweep_lock.sweep_access(root, state) as acquired:
        assert acquired
        return trial_worktree.retry_locked(state)


def one_retry() -> trial_worktree.Result:
    results = retry()
    assert len(results) == 1
    return results[0]


def assert_removed(repo: pathlib.Path, trial: trial_registry.Trial) -> None:
    assert not os.path.lexists(trial.path)
    assert all(entry.path != trial.path for entry in worktrees.list_worktrees(repo))
    if trial.ref:
        assert git_repository.run_git(repo, "show-ref", "--verify", "--quiet", trial.ref, check=False).returncode == 1


def wait_gone(owner: process_identity.ProcessIdentity) -> None:
    # Windowsでは待機の完了後も、終了処理中のプロセスを短時間生存と判定することがある。  # pyfltr: allow-comment
    deadline = time.monotonic() + 30
    while owner.exists():
        assert time.monotonic() < deadline, f"所有プロセスが終了しない: {owner}"
        time.sleep(0.05)


OVERLONG_WORD = "x" * 4097
"""シェル本文の判定不能の経路を試す語。本文全体のパスの解決を、基点の長さによらずENAMETOOLONGにする。  pyfltr: allow-comment

Linuxのパスの解決は、存在しない要素で先にENOENTを返して続けるため、長い要素だけではENAMETOOLONGにならない。
本文全体がPATH_MAX（4096バイト）を超えた時だけその経路に入るため、この語だけで上限を超える長さにする。
"""


def assert_overlong_shell_body(body: str) -> None:
    candidate = body.split("=", 1)[-1]
    assert len(os.fsencode(candidate)) > 4096, "本文が判定不能の経路に入る長さに届かない"


# Claude Code 2.1.337のBashツールの本文の前置き（2026-12-07、euryale）。パスは試験用。  # pyfltr: allow-comment
CLAUDE_BASH_HEAD = """source {snapshot} 2>/dev/null || true && export PATH={scripts}:"$PATH"
export AGENT_TOOLKIT_RUNTIME_DATA={data}
export AGENT_TOOLKIT_COMMIT_HOOKS={hooks}
export AGENT_TOOLKIT_COMMIT_CLAUDE_ROOT={root}
export AGENT_TOOLKIT_COMMIT_CLAUDE_UV={uv}
export AGENT_TOOLKIT_COMMIT_CLAUDE_LAUNCH_CACHE={cache}
export AGENT_TOOLKIT_COMMIT_CLAUDE_NATIVE={native}
export AGENT_TOOLKIT_COMMIT_CLAUDE_PREPARED_PYTHON=''
export AGENT_TOOLKIT_COMMIT_CLAUDE_PYTHON=''
case " ${{GIT_CONFIG_PARAMETERS-}}" in
  *" "''"'"'core.hooksPath'"'"'='"'"'{hooks}'"'"'') ;;
  *) export GIT_CONFIG_PARAMETERS="${{GIT_CONFIG_PARAMETERS:+$GIT_CONFIG_PARAMETERS }}"''"'"'core.hooksPath'"'"'='"'"'{hooks}'"'"'' ;;
esac
"""  # noqa: E501
CLAUDE_BASH_MIDDLE = r""": && \builtin shopt -u extglob 2>/dev/null || true && { \builtin unalias -- 'which'; \builtin unset -f -- 'which'; } >/dev/null 2>&1 || true && { \builtin unalias -- 'unsetenv'; \builtin unset -f -- 'unsetenv'; } >/dev/null 2>&1 || true && { 'eval' 'case ":${LD_LIBRARY_PATH:-/}:" in *[:\;][!/]*) __cc_lib_rest="${LD_LIBRARY_PATH}:"; __cc_lib_kept=; __cc_lib_drop=; while :; do case "$__cc_lib_rest" in '"'"''"'"') break;; esac; __cc_lib_size=${#__cc_lib_rest}; __cc_lib_entry="${__cc_lib_rest%%[:;]*}"; __cc_lib_rest="${__cc_lib_rest#"$__cc_lib_entry"?}"; case $((${#__cc_lib_rest} < __cc_lib_size)) in 0*) __cc_lib_drop=1; break;; esac; case "$__cc_lib_entry" in /*|'"'"'$ORIGIN'"'"'|'"'"'$ORIGIN/'"'"'*|'"'"'${ORIGIN}'"'"'|'"'"'${ORIGIN}/'"'"'*) __cc_lib_kept="${__cc_lib_kept:+${__cc_lib_kept}:}$__cc_lib_entry";; *) __cc_lib_drop=1;; esac; done; case "$__cc_lib_drop" in '"'"''"'"') ;; *) ( LD_LIBRARY_PATH= ) 2>/dev/null && LD_LIBRARY_PATH="${__cc_lib_kept:-/dev/null/none}";; esac; unset -v __cc_lib_rest __cc_lib_kept __cc_lib_entry __cc_lib_size __cc_lib_drop;; esac' 2>/dev/null || :; }"""  # noqa: E501


def claude_bash_body(base: pathlib.Path, command: str, *, stdin: bool = True) -> str:
    paths = {name: base / name for name in ("snapshot", "scripts", "data", "hooks", "root", "uv", "cache", "native")}
    head = CLAUDE_BASH_HEAD.format(**paths)
    redirect = " < /dev/null" if stdin else ""
    return f"{head}{CLAUDE_BASH_MIDDLE} && eval {shlex.quote(command)}{redirect} && pwd -P >| {base / 'cwd-record'}"
