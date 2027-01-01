import os
import pathlib
import shlex
import shutil
import time
from collections.abc import Callable

import pytest

from agent_toolkit._atk import trial_worktree, worktree_usage
from agent_toolkit._atk.managed_temp import paths, sweep_lock, trial_registry
from agent_toolkit._common import process_identity
from agent_toolkit._git import worktrees
from agent_toolkit._testing import git_repository


@pytest.fixture(autouse=True, name="scan_processes")
def scan_processes_fixture(monkeypatch: pytest.MonkeyPatch):
    original = worktree_usage._external_process_paths
    monkeypatch.setattr(worktree_usage, "_external_process_paths", lambda **_kwargs: iter(()))
    return original


@pytest.fixture(name="template")
def template_fixture(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str, Callable[[pathlib.Path], None]], pathlib.Path]:
    """Windowsではプロセスの起動が遅いため、Gitで作る試験の準備は、ワーカーごとに1回だけ作って写す。
    pyfltr: allow-comment(判断の理由)
    """
    root = tmp_path_factory.getbasetemp() / "trial-worktree-templates"

    def prepare(name: str, build: Callable[[pathlib.Path], None]) -> pathlib.Path:
        directory = root / name
        if not directory.exists():
            building = root / f"{name}.building"
            shutil.rmtree(building, ignore_errors=True)
            building.mkdir(parents=True)
            build(building)
            building.rename(directory)
        return directory

    return prepare


def _build_repository(directory: pathlib.Path) -> None:
    repo = git_repository.init_repository(
        directory / "repo",
        initial_branch="main",
        files={"tracked.txt": "initial\n", ".gitignore": "*.ignored\n"},
        commit_message="initial",
    )
    shutil.rmtree(repo / ".git" / "hooks", ignore_errors=True)


@pytest.fixture(name="repo")
def repo_fixture(tmp_path: pathlib.Path, template: Callable[..., pathlib.Path]) -> pathlib.Path:
    return shutil.copytree(template("plain", _build_repository) / "repo", tmp_path / "repo")


SUBMODULE = ("-c", "protocol.file.allow=always", "submodule")


@pytest.fixture(name="add_submodule")
def add_submodule_fixture(
    repo: pathlib.Path, tmp_path: pathlib.Path, template: Callable[..., pathlib.Path]
) -> Callable[[str], None]:
    def add(path: str) -> None:
        def build(directory: pathlib.Path) -> None:
            source = shutil.copytree(template("plain", _build_repository) / "repo", directory / "repo")
            origin = git_repository.init_repository(
                directory / "sub-origin", files={"sub.txt": "initial\n"}, commit_message="initial"
            )
            git_repository.run_git(source, *SUBMODULE, "add", origin.as_posix(), path)
            git_repository.commit_all(source, "add submodule")
            for config in _configs(source, path):
                text = config.read_text(encoding="utf-8")
                assert origin.as_posix() in text
                config.write_text(text.replace(origin.as_posix(), _ORIGIN), encoding="utf-8")

        prepared = template(f"submodule-{path.replace('/', '-')}", build)
        origin = shutil.copytree(prepared / "sub-origin", tmp_path / "sub-origin")
        shutil.copytree(prepared / "repo", repo, copy_function=_copy_unless_stored, dirs_exist_ok=True)
        for config in _configs(repo, path):
            config.write_text(config.read_text(encoding="utf-8").replace(_ORIGIN, origin.as_posix()), encoding="utf-8")

    return add


_ORIGIN = "@SUB_ORIGIN@"


def _configs(repo: pathlib.Path, path: str) -> tuple[pathlib.Path, pathlib.Path]:
    return repo / ".git" / "config", repo / ".git" / "modules" / path / "config"


def _copy_unless_stored(source: str, destination: str) -> str:
    # Gitのオブジェクトは読み取り専用で上書きできず、同じ名前なら中身も同じである。 pyfltr: allow-comment(外部制約)
    return (
        destination
        if "objects" in pathlib.Path(destination).parts and os.path.exists(destination)
        else shutil.copy2(source, destination)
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
    # Windowsでは待機の完了後も、終了処理中のプロセスを短時間生存と判定することがある。 pyfltr: allow-comment(外部制約)
    deadline = time.monotonic() + 30
    while owner.exists():
        assert time.monotonic() < deadline, f"所有プロセスが終了しない: {owner}"
        time.sleep(0.05)


OVERLONG_WORD = "x" * 4097
"""Linuxのパスの解決は、存在しない要素で先にENOENTを返して続けるため、長い要素だけではENAMETOOLONGにならない。
pyfltr: allow-comment(外部制約)
"""


def assert_overlong_shell_body(body: str) -> None:
    candidate = body.split("=", 1)[-1]
    assert len(os.fsencode(candidate)) > 4096, "本文が判定不能の経路に入る長さに届かない"


CLAUDE_BASH_HEAD = """source {snapshot} 2>/dev/null || true && export PATH={scripts}:"$PATH"
export AGENT_TOOLKIT_RUNTIME_DATA={data}
exec </dev/null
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
"""
CLAUDE_BASH_MIDDLE = r""": && \builtin shopt -u extglob 2>/dev/null || true && { \builtin unalias -- 'which'; \builtin unset -f -- 'which'; } >/dev/null 2>&1 || true && { \builtin unalias -- 'unsetenv'; \builtin unset -f -- 'unsetenv'; } >/dev/null 2>&1 || true && { 'eval' 'case ":${LD_LIBRARY_PATH:-/}:" in *[:\;][!/]*) __cc_lib_rest="${LD_LIBRARY_PATH}:"; __cc_lib_kept=; __cc_lib_drop=; while :; do case "$__cc_lib_rest" in '"'"''"'"') break;; esac; __cc_lib_size=${#__cc_lib_rest}; __cc_lib_entry="${__cc_lib_rest%%[:;]*}"; __cc_lib_rest="${__cc_lib_rest#"$__cc_lib_entry"?}"; case $((${#__cc_lib_rest} < __cc_lib_size)) in 0*) __cc_lib_drop=1; break;; esac; case "$__cc_lib_entry" in /*|'"'"'$ORIGIN'"'"'|'"'"'$ORIGIN/'"'"'*|'"'"'${ORIGIN}'"'"'|'"'"'${ORIGIN}/'"'"'*) __cc_lib_kept="${__cc_lib_kept:+${__cc_lib_kept}:}$__cc_lib_entry";; *) __cc_lib_drop=1;; esac; done; case "$__cc_lib_drop" in '"'"''"'"') ;; *) ( LD_LIBRARY_PATH= ) 2>/dev/null && LD_LIBRARY_PATH="${__cc_lib_kept:-/dev/null/none}";; esac; unset -v __cc_lib_rest __cc_lib_kept __cc_lib_entry __cc_lib_size __cc_lib_drop;; esac' 2>/dev/null || :; }"""


def claude_bash_body(base: pathlib.Path, command: str, *, stdin: bool = True) -> str:
    paths = {name: base / name for name in ("snapshot", "scripts", "data", "hooks", "root", "uv", "cache", "native")}
    head = CLAUDE_BASH_HEAD.format(**paths)
    redirect = " < /dev/null" if stdin else ""
    return f"{head}{CLAUDE_BASH_MIDDLE} && eval {shlex.quote(command)}{redirect} && pwd -P >| {base / 'cwd-record'}"
