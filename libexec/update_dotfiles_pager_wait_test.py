"""表示の終了待ちだけが残った`git branch`の判別を、端末とpagerを持つ実際のgitで確かめる。  pyfltr: allow-comment"""

import contextlib
import os
import pathlib
import shlex
import subprocess
import sys
import time
from collections.abc import Generator
from typing import Any

import psutil
import pytest
from agent_toolkit._git import stale_lock
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402
    import update_dotfiles_git  # noqa: E402
    import update_dotfiles_pager_wait  # noqa: E402
    import update_dotfiles_process  # noqa: E402
    import update_dotfiles_runtime  # noqa: E402
    from update_dotfiles_test_helpers import (  # noqa: E402
        _REAL_UPDATE_GIT_WITH_RECOVERY,
        _create_git_pair,
        _fake_run,
        _git,
        _PacedTime,
        _patch_real_pull,
        _push_upstream_change,
    )
    from update_dotfiles_test_helpers import _isolate_update_reports as _isolate_update_reports  # noqa: E402
    from update_dotfiles_test_helpers import _no_codex_processes as _no_codex_processes  # noqa: E402
    from update_dotfiles_test_helpers import _own_git_process_scan as _own_git_process_scan  # noqa: E402
    from update_dotfiles_test_helpers import _separate_git_recovery as _separate_git_recovery  # noqa: E402
    from update_dotfiles_test_helpers import _skip_agent_toolkit_prepare as _skip_agent_toolkit_prepare  # noqa: E402

_LINUX_ONLY = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/procで表示待ちを判別するLinuxで検証する")


@pytest.fixture(autouse=True)
def _unambiguous_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """別名の試験は実行環境の相対PATHやGIT_EXEC_PATHを継承せず、曖昧な条件は個別に加える。  pyfltr: allow-comment"""
    if sys.platform.startswith("linux"):
        paths = [item for item in os.get_exec_path() if os.path.isabs(item)]
        # CIのminimum-gitはGIT_EXEC_PATHを設定するシェルなので、同じ配布物のgitを直接起動する。  pyfltr: allow-comment
        if os.environ.get("AGENT_TOOLKIT_TEST_GIT"):
            directory = _git(pathlib.Path.cwd(), "--exec-path")
            if (pathlib.Path(directory) / "git").is_file():
                paths.insert(0, directory)
        monkeypatch.setenv("PATH", os.pathsep.join(paths))
        monkeypatch.delenv("GIT_EXEC_PATH", raising=False)


_HOLD = (
    "import pathlib, sys, time\n"
    "ready, release, mode = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]\n"
    "if mode == 'read': sys.stdin.buffer.read()\n"
    "ready.touch()\n"
    "deadline = time.monotonic() + 60\n"
    "while not release.exists() and time.monotonic() < deadline: time.sleep(0.02)\n"
)


def _hold_command(tmp_path: pathlib.Path, name: str, mode: str) -> tuple[str, pathlib.Path, pathlib.Path]:
    script = tmp_path / "hold.py"
    script.write_text(_HOLD, encoding="utf-8")
    ready, release = tmp_path / f"{name}-ready", tmp_path / f"{name}-release"
    return " ".join(shlex.quote(str(value)) for value in (sys.executable, script, ready, release, mode)), ready, release


def _wait_for(ready: pathlib.Path, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 15
    while not ready.exists():
        assert process.poll() is None
        assert time.monotonic() < deadline
        time.sleep(0.02)


@contextlib.contextmanager
def _paged_git(
    tmp_path: pathlib.Path,
    local: pathlib.Path,
    arguments: list[str],
    *,
    pager_reads: bool = True,
    extra_env: dict[str, str] | None = None,
) -> Generator[subprocess.Popen[bytes]]:
    """端末を標準入出力に持つgitを起動してpagerを開いたままにし、終了時にpagerを閉じてgitを回収する。  pyfltr: allow-comment"""
    if sys.platform == "win32":
        pytest.skip("端末はPOSIXで作る")
    pager, ready, release = _hold_command(tmp_path, "pager", "read" if pager_reads else "hold")
    env = {**os.environ, "GIT_PAGER": pager, "TERM": "xterm", **(extra_env or {})}
    primary, secondary = os.openpty()
    process = subprocess.Popen(["git", *arguments], cwd=local, env=env, stdin=secondary, stdout=secondary, stderr=secondary)  # noqa: S603
    os.close(secondary)
    try:
        _wait_for(ready, process)
        yield process
    finally:
        release.touch()
        try:
            process.wait(timeout=15)
        finally:
            os.close(primary)


@contextlib.contextmanager
def _other_git(tmp_path: pathlib.Path, local: pathlib.Path) -> Generator[None]:
    """表示待ちではない、同じリポジトリで動作中のgit。  pyfltr: allow-comment"""
    hold, ready, release = _hold_command(tmp_path, "other", "hold")
    process = subprocess.Popen(  # noqa: S603
        ["git", "-c", f"alias.linger=!{hold}", "linger"], cwd=local, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        _wait_for(ready, process)
        yield
    finally:
        release.touch()
        process.wait(timeout=15)


def _pager_owner(process: subprocess.Popen[bytes], tmp_path: pathlib.Path) -> int | None:
    """試験のpager（`pager-ready`を引数に持つプロセス）から親をたどり、最も近いgitのPIDを返す。  pyfltr: allow-comment"""
    marker = str(tmp_path / "pager-ready")
    for candidate in psutil.Process(process.pid).children(recursive=True):
        if marker in candidate.cmdline():
            for ancestor in candidate.parents():
                argv = ancestor.cmdline()
                if argv and os.path.basename(argv[0]) == "git":
                    return ancestor.pid
    return None


def _wait_listing_finished(process: subprocess.Popen[bytes], tmp_path: pathlib.Path) -> None:
    deadline = time.monotonic() + 15
    while True:
        pid = _pager_owner(process, tmp_path)
        with contextlib.suppress(OSError):
            if (
                pid is not None
                and update_dotfiles_pager_wait._closed_output(pid)
                and update_dotfiles_pager_wait._waiting_for_child(pid)
            ):
                return
        assert time.monotonic() < deadline, "gitが表示の終了待ちに入らない"
        time.sleep(0.02)


def _assert_skipped(capsys: pytest.CaptureFixture[str], *, waited: bool = True) -> None:
    """見送りを確かめる。ロックの無い経路では、関連gitの終了を待った後の見送りであることも確かめる。  pyfltr: allow-comment"""
    err = capsys.readouterr().err
    assert "のためGit更新は未完了です。" in err
    if waited:
        assert "ロックを持たない実行中のgitの終了を待っています" in err


@_LINUX_ONLY
@pytest.mark.parametrize("arguments", [["branch"], ["b"]])
def test_update_proceeds_while_branch_listing_waits_for_pager(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    """表示の終了待ちだけが残った`git branch`（別名`b`経由を含む）は待たずに更新する。  pyfltr: allow-comment"""
    local, seed, _remote = _create_git_pair(tmp_path)
    _git(local, "config", "alias.b", "branch")
    head = _git(local, "rev-parse", "HEAD")
    upstream = _push_upstream_change(local, seed)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    with update_dotfiles_runtime.configure_persistent_log("test"), _paged_git(tmp_path, local, arguments) as process:
        _wait_listing_finished(process, tmp_path)
        assert process.pid in {item.pid for item in update_dotfiles_git._scan_git_processes().processes}
        assert update_dotfiles_git._any_git_operation()

        # 判別がなければ、従来どおり待機の上限で見送る（実ログの失敗の再現）。  pyfltr: allow-comment
        with monkeypatch.context() as before:
            before.setattr(update_dotfiles_pager_wait, "finished_branch_listings", lambda *_args, **_kwargs: frozenset())
            before.setattr(update_dotfiles_git, "time", _PacedTime())
            assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=1) == 1
        _assert_skipped(capsys)
        assert _git(local, "rev-parse", "HEAD") == head

        assert not update_dotfiles_git._scan_blocking_git_processes().processes
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10) == 0
        assert process.poll() is None
        log = update_dotfiles_runtime.LOG_PATH.read_text(encoding="utf-8")
    assert process.returncode == 0
    assert _git(local, "rev-parse", "HEAD") == upstream
    stderr = capsys.readouterr().err
    assert "終了を待っています" not in stderr
    assert "未完了" not in stderr
    assert log.count("表示の終了待ちだけが残ったgit branchを待機対象から外します") == 1
    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10) == 0


def _install_exec_hook(local: pathlib.Path) -> None:
    hook = local / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexec git branch\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)


@_LINUX_ONLY
@pytest.mark.parametrize(
    ("alias", "arguments", "pager_reads"),
    [
        ("branch", ["branch", "--list"], True),
        ("branch --all", ["b"], True),
        ("!git branch", ["b"], True),
        ("branch", ["-c", "color.ui=never", "branch"], True),
        ("branch", ["branch"], False),
        ("branch", ["commit"], True),
    ],
    ids=["list-option", "alias-with-option", "shell-alias", "global-option", "pager-not-reading", "builtin-hook-exec"],
)
def test_update_keeps_skipping_for_other_paged_git(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    alias: str,
    arguments: list[str],
    pager_reads: bool,
) -> None:
    """引数・別名・組込コマンド・pagerの状態が確実に判別できる形でなければ、従来どおり見送る。  pyfltr: allow-comment"""
    local, seed, _remote = _create_git_pair(tmp_path)
    _git(local, "config", "alias.b", alias)
    if arguments[0] == "commit":
        # 組込コマンドは同名の別名より優先される。hookが`git branch`へexecしても別名の実行ではない。  pyfltr: allow-comment
        _git(local, "config", "alias.commit", "branch")
        _install_exec_hook(local)
        # exec-pathの`git-commit`の有無によらず、組込コマンドの判定で見送ることを確かめる。  pyfltr: allow-comment
        monkeypatch.setattr(update_dotfiles_pager_wait, "_external_command_exists", lambda *_args: False)
        (local / "tracked.txt").write_text("staged\n", encoding="utf-8")
        _git(local, "add", "tracked.txt")
    if not pager_reads:
        # pagerが読まない間、gitはpipeへの書き込みで止まり、標準出力を閉じない。  pyfltr: allow-comment
        refs = "".join(f"create refs/heads/{'x' * 120}{number} HEAD\n" for number in range(1200))
        subprocess.run(["git", "update-ref", "--stdin"], cwd=local, input=refs, text=True, check=True)  # noqa: S603
    head = _git(local, "rev-parse", "HEAD")
    _push_upstream_change(local, seed)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_process, "run_git_pull", lambda *_args, **_kwargs: pytest.fail("pull開始"))
    monkeypatch.setattr(update_dotfiles_git, "time", _PacedTime())
    with _paged_git(tmp_path, local, arguments, pager_reads=pager_reads, extra_env={"GIT_EDITOR": "true"}) as process:
        if pager_reads:
            _wait_listing_finished(process, tmp_path)
        assert process.pid in {item.pid for item in update_dotfiles_git._scan_blocking_git_processes().processes}
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=1) == 1
        assert process.poll() is None
    assert _git(local, "rev-parse", "HEAD") == head
    _assert_skipped(capsys, waited=arguments[0] != "commit")


@_LINUX_ONLY
def test_update_keeps_skipping_when_other_git_runs_beside_listing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    _git(local, "config", "alias.b", "branch")
    head = _git(local, "rev-parse", "HEAD")
    _push_upstream_change(local, seed)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_process, "run_git_pull", lambda *_args, **_kwargs: pytest.fail("pull開始"))
    monkeypatch.setattr(update_dotfiles_git, "time", _PacedTime())
    with _paged_git(tmp_path, local, ["b"]) as process, _other_git(tmp_path, local):
        _wait_listing_finished(process, tmp_path)
        blocking = {item.pid for item in update_dotfiles_git._scan_blocking_git_processes().processes}
        assert blocking
        assert process.pid not in blocking
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=1) == 1
    assert _git(local, "rev-parse", "HEAD") == head
    _assert_skipped(capsys)


@_LINUX_ONLY
@pytest.mark.parametrize(
    "reader", ["_waiting_for_child", "_closed_output", "_is_pager", "_resolves_to_branch", "_external_command_exists"]
)
def test_listing_is_not_exempt_when_state_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, reader: str
) -> None:
    local, _seed, _remote = _create_git_pair(tmp_path)
    _git(local, "config", "alias.b", "branch")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    with _paged_git(tmp_path, local, ["b"]) as process:
        _wait_listing_finished(process, tmp_path)
        assert not update_dotfiles_git._scan_blocking_git_processes().processes

        def deny(*_args: object, **_kwargs: object) -> Any:
            raise PermissionError("denied")

        monkeypatch.setattr(update_dotfiles_pager_wait, reader, deny)
        assert process.pid in {item.pid for item in update_dotfiles_git._scan_blocking_git_processes().processes}


@_LINUX_ONLY
def test_alias_resolution_ignores_unrelated_git_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """別名の解決に使う子へ、親の設定解決に関係しないGitの環境変数（trace先など）を渡さない。  pyfltr: allow-comment"""
    local, _seed, _remote = _create_git_pair(tmp_path)
    _git(local, "config", "alias.b", "branch")
    trace = tmp_path / "trace.log"
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    with _paged_git(tmp_path, local, ["b"], extra_env={"GIT_TRACE": str(trace)}) as process:
        _wait_listing_finished(process, tmp_path)
        assert trace.exists()
        trace.unlink()
        assert not update_dotfiles_git._scan_blocking_git_processes().processes
        assert not trace.exists()


@_LINUX_ONLY
def test_update_main_reaches_later_stages_beside_listing(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """表示待ちの`git b`が残っていても、Git更新の後のchezmoiの段まで完了する。  pyfltr: allow-comment"""
    local, seed, _remote = _create_git_pair(tmp_path)
    _git(local, "config", "alias.b", "branch")
    upstream = _push_upstream_change(local, seed)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    monkeypatch.setattr(update_dotfiles_git, "update_git_with_recovery", _REAL_UPDATE_GIT_WITH_RECOVERY)
    _patch_real_pull(monkeypatch, local)
    monkeypatch.setattr(update_dotfiles_git, "time", _PacedTime())
    with _paged_git(tmp_path, local, ["b"]) as process:
        _wait_listing_finished(process, tmp_path)
        calls: list[list[str]] = []
        fake_run = _fake_run({}, calls)
        real_run = subprocess.run

        def run(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            # 走査・判別・pullのgitは実体で通し、chezmoiなど後続の段だけを代用する。  pyfltr: allow-comment
            if os.path.basename(str(argv[0])) == "git":
                return real_run(argv, *args, **kwargs)
            return fake_run(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run)
        assert update_dotfiles.main() == 0
        assert process.poll() is None
    assert [call[1] for call in calls if call[0] == "chezmoi"] == ["init", "status", "diff", "apply"]
    assert _git(local, "rev-parse", "HEAD") == upstream


@_LINUX_ONLY
@pytest.mark.parametrize("ambiguity", ["external-command", "exec-path-environment", "relative-path"])
def test_alias_parent_is_not_exempt_when_resolution_is_ambiguous(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, ambiguity: str
) -> None:
    """外部コマンドの存在や、親の環境で別名の解決を確かめられない場合は、別名の親を待機対象に残す。  pyfltr: allow-comment"""
    local, _seed, _remote = _create_git_pair(tmp_path)
    _git(local, "config", "alias.b", "branch")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    commands = tmp_path / "commands"
    commands.mkdir()
    extra_env = {"PATH": os.pathsep.join([str(commands), os.environ.get("PATH", "")])}
    if ambiguity == "exec-path-environment":
        extra_env["GIT_EXEC_PATH"] = _git(local, "--exec-path")
    if ambiguity == "relative-path":
        extra_env["PATH"] = os.pathsep.join(["relative-commands", extra_env["PATH"]])
    with _paged_git(tmp_path, local, ["b"], extra_env=extra_env) as process:
        _wait_listing_finished(process, tmp_path)
        if ambiguity == "external-command":
            # 同名の外部コマンドは別名より優先されるため、親を別名の実行と確かめられない。  pyfltr: allow-comment
            (commands / "git-b").write_text("#!/bin/sh\n", encoding="utf-8")
        blocking = {item.pid for item in update_dotfiles_git._scan_blocking_git_processes().processes}
        assert blocking == {process.pid}


@_LINUX_ONLY
def test_stale_index_lock_is_kept_while_listing_waits_for_pager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """所有記録のない標準ロックは、表示待ちの`git b`が残る間は回収せず見送る。  pyfltr: allow-comment"""
    local, _seed, _remote = _create_git_pair(tmp_path)
    _git(local, "config", "alias.b", "branch")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_git, "_update_owned_git", lambda *_args, **_kwargs: pytest.fail("変更開始"))
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.01)
    lock = local / ".git" / "index.lock"
    with _paged_git(tmp_path, local, ["b"]) as process:
        _wait_listing_finished(process, tmp_path)
        lock.write_bytes(b"")
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=1) == 1
        assert process.poll() is None
    assert lock.exists()
    err = capsys.readouterr().err
    assert "git-active" in err
    assert "回収しませんでした" in err


def test_listing_is_not_exempt_outside_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    found = [stale_lock.ProcessInfo(os.getpid(), "git")]
    monkeypatch.setattr(update_dotfiles_pager_wait, "_finished_listing", lambda _process: True)
    monkeypatch.setattr(update_dotfiles_pager_wait.sys, "platform", "linux")
    assert update_dotfiles_pager_wait.finished_branch_listings(found, base_env=dict) == {os.getpid()}
    monkeypatch.setattr(update_dotfiles_pager_wait.sys, "platform", "win32")
    assert not update_dotfiles_pager_wait.finished_branch_listings(found, base_env=dict)
