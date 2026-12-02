# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

# pylint: disable=protected-access

import contextlib
import ctypes
import io
import os
import pathlib
import subprocess
import sys
import types
import typing

import psutil
import pytest
from agent_toolkit._testing import late_descendant

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import update_dotfiles  # noqa: E402  # pylint: disable=wrong-import-position
import update_dotfiles_git  # noqa: E402  # pylint: disable=wrong-import-position
import update_dotfiles_process  # noqa: E402  # pylint: disable=wrong-import-position
import update_dotfiles_runtime  # noqa: E402  # pylint: disable=wrong-import-position
import update_dotfiles_stashing  # noqa: E402  # pylint: disable=wrong-import-position
from update_dotfiles_test_helpers import (  # noqa: E402  # pylint: disable=wrong-import-position
    _fake_popen,
    _fake_run,
    _FakePopen,
    _TimeoutPopen,
)
from update_dotfiles_test_helpers import _isolate_sync_report as _isolate_sync_report  # noqa: E402  # pylint: disable=wrong-import-position
from update_dotfiles_test_helpers import _logs_environment as _logs_environment  # noqa: E402  # pylint: disable=wrong-import-position
from update_dotfiles_test_helpers import _no_codex_processes as _no_codex_processes  # noqa: E402  # pylint: disable=wrong-import-position
from update_dotfiles_test_helpers import _own_git_process_scan as _own_git_process_scan  # noqa: E402  # pylint: disable=wrong-import-position
from update_dotfiles_test_helpers import _real_stash_runtime as _real_stash_runtime  # noqa: E402  # pylint: disable=wrong-import-position
from update_dotfiles_test_helpers import _separate_git_recovery as _separate_git_recovery  # noqa: E402  # pylint: disable=wrong-import-position
from update_dotfiles_test_helpers import _skip_agent_toolkit_prepare as _skip_agent_toolkit_prepare  # noqa: E402  # pylint: disable=wrong-import-position

from pytools._internal import common  # noqa: E402  # pylint: disable=wrong-import-position


@pytest.mark.parametrize(("text", "expected"), [("0", None), ("5", 5)])
def test_parse_git_timeout_without_environment(text: str, expected: int | None) -> None:
    assert update_dotfiles_process.parse_git_timeout(text) == expected


@pytest.mark.parametrize("text", ["", "one", "-1"])
def test_parse_git_timeout_rejects_invalid_values(text: str) -> None:
    with pytest.raises(ValueError):
        update_dotfiles_process.parse_git_timeout(text)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:owner/repo.git", "https://github.com/owner/repo.git"),
        ("ssh://git@github.com/owner/repo", "https://github.com/owner/repo"),
        ("git@github.com:owner/..", None),
        ("git@example.com:owner/repo", None),
    ],
)
def test_github_https_url_is_limited_to_same_github_repository(url: str, expected: str | None) -> None:
    assert update_dotfiles_process.github_https_url(url) == expected


@pytest.mark.parametrize(
    ("operation", "action", "expected"),
    [
        ("MERGE_HEAD", None, "git merge --continue"),
        ("sequencer", None, "git cherry-pickまたはgit revert"),
        (True, None, "進行中のGit操作が終了してから"),
        ("MERGE_HEAD", "競合を先に解消してください。", "競合を先に解消してください。"),
    ],
)
def test_skip_message_preserves_operation_specific_action(operation: str | bool, action: str | None, expected: str) -> None:
    assert expected in update_dotfiles_git.skip_message("進行中の操作", operation, action)


def test_run_git_pull_disables_mise_auto_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """工程1のサブプロセス起動が`MISE_AUTO_INSTALL=0`を含む環境で実行される。"""
    calls: list[list[str]] = []
    environments: list[dict[str, str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls, environments=environments))

    assert update_dotfiles_process.run_git_pull(1, 4) == 0  # pylint: disable=protected-access
    assert environments[0]["MISE_AUTO_INSTALL"] == "0"


def test_run_git_pull_disables_submodule_recursion(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))

    assert update_dotfiles_process.run_git_pull(1, 4) == 0  # pylint: disable=protected-access
    argv = calls[0]
    assert argv[argv.index("-c") + 1] == "submodule.recurse=false"
    assert argv.index("-c") < argv.index("pull")


def test_run_git_pull_decodes_output_as_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    """工程1の取得出力をUTF-8でデコードする。"""
    calls: list[list[str]] = []
    encodings: list[str | None] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls, encodings=encodings))

    assert update_dotfiles_process.run_git_pull(1, 4) == 0  # pylint: disable=protected-access
    assert encodings == ["utf-8"]


@pytest.mark.parametrize("probe", ["timeout", "success", "denied"])
def test_github_transport_recovery_preserves_repository_and_budget(monkeypatch: pytest.MonkeyPatch, probe: str) -> None:
    calls: list[list[str]] = []
    environments: list[dict[str, str]] = []
    timeouts: list[int | None] = []
    reclaimed: list[int] = []
    url = "git@github.com:example/dotfiles.git"

    def popen(argv: list[str], **kwargs: typing.Any) -> _FakePopen:
        if "ls-remote" in argv and probe == "timeout":
            environments.append(dict(kwargs["env"]))
            return _TimeoutPopen(argv, calls, communicate_timeouts=timeouts)
        return _FakePopen(
            argv,
            calls,
            returncode=128 if "ls-remote" in argv and probe == "denied" else 0,
            communicate_timeouts=timeouts,
            environments=environments,
            **kwargs,
        )

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(update_dotfiles_process, "kill_process_tree", lambda child, **_kwargs: reclaimed.append(child.pid))
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: False))
    ticks = iter([10.0, 12.0])
    monkeypatch.setattr(update_dotfiles_process.time, "monotonic", lambda: next(ticks, 12.0))

    assert update_dotfiles_process.run_git_pull(1, 4, timeout=60, remote_url=url) == 0
    assert calls[0][-3:] == ["ls-remote", url, "HEAD"]
    pull = calls[1]
    if probe == "timeout":
        assert "url.https://github.com/example/dotfiles.git.insteadOf=" + url in pull
        assert "credential.helper=" in pull
        assert environments[-1]["GIT_TERMINAL_PROMPT"] == "0"
        assert reclaimed == [_FakePopen.pid]
    else:
        assert not any("insteadOf" in argument for argument in pull)
        assert not reclaimed
    assert timeouts[-1] == 58


@pytest.mark.parametrize(
    "url", ["git@other.example:org/repo.git", "git@github.com:../repo.git", "https://github.com/org/repo.git"]
)
def test_transport_recovery_does_not_rewrite_other_urls(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """正準GitHub SSH以外を別のURLへ切り替えない。"""
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: False))
    assert update_dotfiles_process.run_git_pull(1, 4, remote_url=url) == 0
    assert len(calls) == 1
    assert not any("insteadOf" in argument for argument in calls[0])


@pytest.mark.parametrize(("interactive", "timeout"), [(True, 60), (False, None)])
def test_transport_recovery_preserves_terminal_and_explicit_unlimited_wait(
    monkeypatch: pytest.MonkeyPatch, interactive: bool, timeout: int | None
) -> None:
    """端末でのSSH認証と、ユーザーが指定した無期限待機は事前プローブで変更しない。"""
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: interactive))
    assert update_dotfiles_process.run_git_pull(1, 4, timeout=timeout, remote_url="git@github.com:example/dotfiles.git") == 0
    assert len(calls) == 1
    assert "pull" in calls[0]
    assert not any("insteadOf" in argument for argument in calls[0])


@pytest.mark.parametrize(
    ("raw_value", "expected_timeout"),
    [(None, 600), ("17", 17), ("0", None)],
)
def test_git_timeout_environment_is_applied(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    raw_value: str | None,
    expected_timeout: int | None,
) -> None:
    """未設定・正数・0をgit pullの待機上限へ反映する。"""
    if raw_value is None:
        monkeypatch.delenv("UPDATE_DOTFILES_GIT_TIMEOUT_SEC", raising=False)
    else:
        monkeypatch.setenv("UPDATE_DOTFILES_GIT_TIMEOUT_SEC", raw_value)
    calls: list[list[str]] = []
    communicate_timeouts: list[int | None] = []
    monkeypatch.setattr(
        subprocess,
        "Popen",
        _fake_popen({}, calls, communicate_timeouts=communicate_timeouts),
    )
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "locks" / "update-dotfiles.lock")

    assert update_dotfiles.main() == 0
    assert communicate_timeouts == [expected_timeout]


@pytest.mark.parametrize("raw_value", ["-1", "invalid"])
def test_invalid_git_timeout_returns_2_without_starting_process(
    monkeypatch: pytest.MonkeyPatch,
    raw_value: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("UPDATE_DOTFILES_GIT_TIMEOUT_SEC", raw_value)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail(f"Popen: {args}, {kwargs}"))
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail(f"run: {args}, {kwargs}"))

    assert update_dotfiles.main() == 2
    error = capsys.readouterr().err
    assert raw_value in error
    assert "0以上の整数" in error


def test_git_timeout_reclaims_owned_tree_and_limits_output_recovery(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[list[str]] = []
    communicate_timeouts: list[int | None] = []
    process = _TimeoutPopen(
        ["chezmoi", "git"],
        calls,
        output_text="partial output\n",
        error_text="partial error\n",
        communicate_timeouts=communicate_timeouts,
    )
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: process)

    descendants = [types.SimpleNamespace(pid=101), types.SimpleNamespace(pid=102)]
    tree = update_dotfiles_process.process_tree
    monkeypatch.setattr(tree, "collect_descendants", lambda *_args, **_kwargs: descendants)
    reclaimed: list[int] = []

    def reclaim(child, *, known, pins, output_open, **_kwargs):

        assert child is process and known == descendants and pins is not None and output_open
        reclaimed.append(child.pid)
        child.kill()

    monkeypatch.setattr(tree, "stop_owned_process", reclaim)

    assert update_dotfiles_process.run_git_pull(1, 4, timeout=7) == 1  # pylint: disable=protected-access

    assert communicate_timeouts == [7, 30]
    assert reclaimed == [process.pid]
    assert process.kill_calls == 1
    captured = capsys.readouterr()
    assert "partial output" in captured.out
    assert "git pull" in captured.err
    assert "未完了" in captured.err
    assert "7秒" in captured.err
    assert "UPDATE_DOTFILES_GIT_TIMEOUT_SEC" in captured.err
    assert "子孫プロセスを終了" in captured.err


@pytest.mark.parametrize("target", ["dotfiles", "plugin"])
def test_unreclaimed_git_child_stops_update_before_chezmoi(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], target: str
) -> None:
    """時間上限のGit子プロセスを回収できなければ、任意プラグイン更新でも続行せずchezmoiを起動しない。"""
    calls: list[list[str]] = []
    process = _TimeoutPopen(["chezmoi", "git"], calls, output_text="", error_text="", communicate_timeouts=[])
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "locks" / "update-dotfiles.lock")
    if target == "plugin":
        (tmp_path / "plugins" / "extra" / ".git").mkdir(parents=True)
        monkeypatch.setattr(update_dotfiles_git, "update_git_with_recovery", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))
    tree = update_dotfiles_process.process_tree
    failure = tree.ReclaimError(["4242: owned child"], [], context="試験")
    monkeypatch.setattr(tree, "collect_descendants", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(tree, "stop_owned_process", lambda *_args, **_kwargs: failure)

    assert update_dotfiles.main() == 1

    # 偽のPopenは起動したGit段を`chezmoi git`として記録する。chezmoiの再展開・適用の段は起動しない。
    assert not [call for call in calls if call[:2] != ["chezmoi", "git"]]
    assert "回収または所有を確認できないため更新を中止" in capsys.readouterr().err


@pytest.mark.parametrize("platform_name", ["posix", "nt"])
def test_git_timeout_does_not_wait_again_when_output_recovery_times_out(
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
) -> None:
    """二重timeout後は復帰し、POSIXだけが呼出側でpipeを閉じる。"""
    calls: list[list[str]] = []
    communicate_timeouts: list[int | None] = []
    process = _TimeoutPopen(
        ["chezmoi", "git"],
        calls,
        always_timeout=True,
        communicate_timeouts=communicate_timeouts,
    )
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(update_dotfiles_process, "kill_process_tree", lambda _process, **_kwargs: None)

    monkeypatch.setattr(update_dotfiles_process, "os", type("Platform", (), {"name": platform_name}))
    monkeypatch.setattr(update_dotfiles_runtime, "child_env", lambda: {})

    assert update_dotfiles_process.run_git_pull(1, 4, timeout=3) == 1  # pylint: disable=protected-access
    assert communicate_timeouts == [3, 30]
    assert process.stdout.closed is (platform_name == "posix")
    assert process.stderr.closed is (platform_name == "posix")
    process.stdout.close()
    process.stderr.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linuxのsubreaperで列挙外の孫もテスト自身が回収する")
def test_git_pull_closes_real_pipes_after_detached_descendant_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    # Linux prctlの公開定数。孤児の孫を本テストがwaitpidし、PID 1へ残さない。
    libc = ctypes.CDLL(None, use_errno=True)
    previous = ctypes.c_int(0)
    assert libc.prctl(37, ctypes.byref(previous), 0, 0, 0) == 0  # PR_GET_CHILD_SUBREAPER
    pid_path = tmp_path / "holder.pid"
    holder_source = late_descendant.held_source(tmp_path / "pipe.release")
    child_code = (
        "import pathlib, subprocess, sys; "
        f"child = subprocess.Popen([sys.executable, '-c', {holder_source!r}], start_new_session=True); "
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))"
    )
    holder_pid: int | None = None

    def restore_subreaper() -> None:
        assert libc.prctl(36, previous.value, 0, 0, 0) == 0

    def reclaim_holder() -> None:
        nonlocal holder_pid
        if holder_pid is None and pid_path.exists():
            holder_pid = int(pid_path.read_text(encoding="utf-8"))
        if holder_pid is not None:
            os.kill(holder_pid, 9)
            os.waitpid(holder_pid, 0)

    with contextlib.ExitStack() as cleanup:
        assert libc.prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
        cleanup.callback(restore_subreaper)
        process = cleanup.enter_context(
            common.process_scope(
                [sys.executable, "-c", child_code, str(pid_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
            )
        )
        cleanup.callback(reclaim_holder)
        process.wait(timeout=10)
        holder_pid = int(pid_path.read_text(encoding="utf-8"))
        monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
        monkeypatch.setattr(update_dotfiles_runtime, "GIT_OUTPUT_RECOVERY_TIMEOUT_SEC", 0.05)
        with pytest.raises(update_dotfiles_process.GitReclaimError) as raised:
            update_dotfiles_process.run_git_pull(1, 4, timeout=1)
        assert raised.value.reclaim is not None and raised.value.reclaim.unresolved
        assert psutil.pid_exists(holder_pid)
        assert process.stdout is not None and process.stdout.closed
        assert process.stderr is not None and process.stderr.closed
    assert holder_pid is not None and not psutil.pid_exists(holder_pid)


@pytest.mark.parametrize("operation", ["pull", "stash", "probe"])
def test_git_subprocess_closes_both_pipes_when_one_close_fails(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    """POSIXのpipe解放の片側が失敗しても、残る側を閉じて元の例外を返す。"""

    class FailingClose(io.StringIO):
        def close(self) -> None:
            if not self.closed:
                super().close()
                raise OSError("pipe close failed")

    process = _FakePopen(["test"], [])
    process.stdout.close()
    process.stdout = FailingClose()
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(update_dotfiles_runtime, "git_env", lambda: {})
    monkeypatch.setattr(update_dotfiles_process, "os", type("Platform", (), {"name": "posix"}))
    monkeypatch.setattr(update_dotfiles_stashing, "os", type("Platform", (), {"name": "posix"}))
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: False))
    with pytest.raises(OSError, match="pipe close failed"):
        if operation == "pull":
            update_dotfiles_process.run_git_pull(1, 4, timeout=1)
        elif operation == "probe":
            update_dotfiles_process.run_git_pull(1, 4, timeout=1, remote_url="git@github.com:example/dotfiles.git")
        else:
            update_dotfiles_stashing._run_worktree_stash("save")
    assert process.stdout.closed and process.stderr.closed


@pytest.mark.parametrize("retain", [False, True])
def test_git_reclaim_after_root_exit_keeps_retry_ownership(
    retain: bool, host_environ: typing.Callable[[], dict[str, str]]
) -> None:
    source = (
        "import subprocess,sys; child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
        "print(child.pid,flush=True); sys.stdin.readline()"
    )
    tree = update_dotfiles_process.process_tree
    with contextlib.ExitStack() as cleanup:
        process = cleanup.enter_context(
            subprocess.Popen(
                [sys.executable, "-c", source],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                encoding="utf-8",
                env=host_environ(),
            )
        )
        assert process.stdin is not None and process.stdout is not None
        child = psutil.Process(int(process.stdout.readline()))
        cleanup.callback(tree.stop_tree, None, known=[child], timeout=1)
        with tree.ProcessIdentityPins() as pins:
            known = tree.collect_descendants(process.pid, pins=pins)
            process.stdin.write("exit\n")
            process.stdin.flush()
            assert process.wait(timeout=10) == 0
            if retain:
                update_dotfiles_process.kill_process_tree(process, known=known, pins=pins)
                assert not tree.wait_until_released(known, timeout=1)
            else:
                with pytest.raises(update_dotfiles_process.GitReclaimError) as raised:
                    update_dotfiles_process.kill_process_tree(process)
                assert raised.value.reclaim is not None
                assert raised.value.reclaim.unresolved
                assert child.is_running()
