import datetime
import json
import os
import pathlib
import signal
import subprocess
import sys
import time
import types
from collections.abc import Callable
from typing import Any

import pytest
from agent_toolkit._testing import git_repository, isolation
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402
    import update_dotfiles_git  # noqa: E402
    import update_dotfiles_process  # noqa: E402
    import update_dotfiles_runtime  # noqa: E402
    import update_dotfiles_stash  # noqa: E402
    import update_dotfiles_stashing  # noqa: E402
    from update_dotfiles_test_helpers import (  # noqa: E402
        _REAL_UPDATE_GIT_WITH_RECOVERY,
        _assert_saved_changes_survive_gc,
        _create_git_pair,
        _dirty_snapshot,
        _fake_popen,
        _fake_run,
        _git,
        _patch_real_pull,
        _prepare_dirty,
        _TimeoutPopen,
        _track_mise_lock,
    )
    from update_dotfiles_test_helpers import _isolate_update_reports as _isolate_update_reports  # noqa: E402
    from update_dotfiles_test_helpers import _logs_environment as _logs_environment  # noqa: E402
    from update_dotfiles_test_helpers import _no_codex_processes as _no_codex_processes  # noqa: E402
    from update_dotfiles_test_helpers import _own_git_process_scan as _own_git_process_scan  # noqa: E402
    from update_dotfiles_test_helpers import _real_stash_runtime as _real_stash_runtime  # noqa: E402
    from update_dotfiles_test_helpers import _separate_git_recovery as _separate_git_recovery  # noqa: E402
    from update_dotfiles_test_helpers import _skip_agent_toolkit_prepare as _skip_agent_toolkit_prepare  # noqa: E402

pytestmark = pytest.mark.usefixtures("own_process_tree")


def test_save_worktree_uses_repository_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "Popen",
        _fake_popen({}, calls, stdout_by_command={sys.executable: "refs/worktree/test\n"}),
    )

    assert update_dotfiles_stashing.save_worktree("test") == "refs/worktree/test"
    assert calls[0][0] == sys.executable
    assert pathlib.Path(calls[0][1]) == pathlib.Path(update_dotfiles.__file__).with_name("update_dotfiles_stash.py")
    assert calls[0][2:] == ["save", "--label=test"]


@pytest.mark.usefixtures("real_stash_runtime")
def test_real_stash_runtime_keeps_development_state_isolated(tmp_path: pathlib.Path) -> None:
    isolation.assert_development_state_isolated(tmp_path)


@pytest.mark.usefixtures("real_stash_runtime")
def test_alternate_index_is_passed_only_to_update_git(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """本体Gitと退避だけが代替indexを受け取り、pluginとchezmoiは通常環境を使う。"""
    local, _seed, remote = _create_git_pair(tmp_path)
    (local / "tracked.txt").write_text("dirty\n", encoding="utf-8")
    plugin = local / "plugins" / "sample"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(plugin)], check=True)  # noqa: S603, S607
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    monkeypatch.setattr(update_dotfiles_git, "update_git_with_recovery", _REAL_UPDATE_GIT_WITH_RECOVERY)
    seen: list[tuple[list[str], str | None]] = []
    real_popen = subprocess.Popen
    fake_popen = _fake_popen({}, [])
    fake_run = _fake_run({}, [])

    def popen(argv: list[str], **kwargs: Any) -> Any:
        seen.append((argv, kwargs["env"].get("GIT_INDEX_FILE")))
        return fake_popen(argv, **kwargs) if argv[0] == "chezmoi" else real_popen(argv, **kwargs)

    def run(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        seen.append((argv, kwargs["env"].get("GIT_INDEX_FILE")))
        return fake_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "run", run)

    assert update_dotfiles.main() == 0

    def index_of(predicate: Callable[[list[str]], bool]) -> set[str | None]:
        return {index for argv, index in seen if predicate(argv)}

    stash = index_of(lambda argv: argv[0] == sys.executable and "save" in argv)
    main_pull = index_of(lambda argv: argv[:2] == ["chezmoi", "git"] and str(plugin) not in argv)
    assert len(stash) == 1 and None not in stash
    assert main_pull == stash
    assert index_of(lambda argv: str(plugin) in argv and "fetch" in argv) == {None}
    assert index_of(lambda argv: argv[:2] == ["chezmoi", "init"]) == {None}


def test_save_worktree_reports_launcher_failure(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """ランチャー起動不能はtracebackを抑止して文脈付き失敗にする。"""
    real_popen = subprocess.Popen

    def popen(argv: list[str], **kwargs: Any) -> Any:
        if argv[0] == sys.executable:
            raise FileNotFoundError("missing")
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)

    assert update_dotfiles_stashing.save_worktree("test") is None
    captured = capsys.readouterr()
    assert "未コミット内容の退避操作を開始できませんでした" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("always_timeout", [False, True])
def test_old_stash_timeout_continues_update_and_records_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    sync_report_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    always_timeout: bool,
) -> None:
    """旧退避の保護が停止しても有限回の回収で戻り、失敗を記録してpullへ進み、終了コード1で終える。"""
    ref = "refs/worktree/update-dotfiles-old"
    calls: list[list[str]] = []
    process = _TimeoutPopen(
        ["atk", "worktree-stash", "protect", ref],
        calls,
        output_text="partial stdout",
        error_text="partial stderr",
        always_timeout=always_timeout,
    )
    monkeypatch.setattr(update_dotfiles_git, "update_git_with_recovery", _REAL_UPDATE_GIT_WITH_RECOVERY)
    monkeypatch.setattr(update_dotfiles_git, "_git_operation_in_progress", lambda: False)

    def git_capture(*args: str) -> subprocess.CompletedProcess[str]:
        if args[-1] == "index":
            return subprocess.CompletedProcess([], 0, str(tmp_path / "index"), "")
        if "status" in args or "--others" in args:
            return subprocess.CompletedProcess([], 0, "", "")
        return subprocess.CompletedProcess([], 0, ref + "\n", "")

    monkeypatch.setattr(update_dotfiles_process, "_git_capture", git_capture)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    pulls: list[int] = []

    def fake_pull(*_args: object, **_kwargs: object) -> int:
        pulls.append(1)
        return 0

    monkeypatch.setattr(update_dotfiles_process, "run_git_pull", fake_pull)
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
    chezmoi_calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", _fake_run({}, chezmoi_calls))
    killed: list[int] = []
    monkeypatch.setattr(update_dotfiles_process, "kill_process_tree", lambda child: killed.append(child.pid))

    assert update_dotfiles.main() == 1
    assert killed == [process.pid]
    report = json.loads(sync_report_path.read_text(encoding="utf-8"))
    assert pulls == [1]
    assert [call[1] for call in chezmoi_calls] == ["init", "status", "diff", "apply"]
    assert report["failed_stage"] == "過去の退避データの整理"
    assert "120秒以内" in report["stderr_tail"]
    captured = capsys.readouterr()
    assert "worktree-stash" not in captured.out
    assert "過去の退避データを確認できませんでしたが、更新を続けます" in captured.err
    assert "git statusとupdate-dotfiles logs" in captured.err
    log = update_dotfiles_runtime.LOG_PATH.read_text(encoding="utf-8")
    assert "退避操作開始" in log
    assert "退避操作timeout" in log
    if not always_timeout:
        assert "partial stdout" in log
        assert "partial stderr" in report["stderr_tail"]


@pytest.mark.usefixtures("real_stash_runtime")
class TestGitConflictRecovery:
    """一時Git上流でcommit競合と未コミット復元競合からの回復を検証する。"""

    @pytest.mark.cpu_limit(
        1.0,
        reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.376秒。"),
    )
    @pytest.mark.parametrize("dirty", [False, True])
    def test_rebase_conflict_preserves_original_commit_and_tracks_upstream(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, dirty: bool, capsys: pytest.CaptureFixture[str]
    ) -> None:
        local, seed, _remote = _create_git_pair(tmp_path)
        (local / "tracked.txt").write_text("local commit\n", encoding="utf-8")
        _git(local, "add", "tracked.txt")
        _git(local, "commit", "-m", "local")
        original_head = _git(local, "rev-parse", "HEAD")
        if dirty:
            (local / "staged.txt").write_text("staged\n", encoding="utf-8")
            _git(local, "add", "staged.txt")
            (local / "tracked.txt").write_text("unstaged\n", encoding="utf-8")
            (local / "untracked.txt").write_text("untracked\n", encoding="utf-8")
        (seed / "tracked.txt").write_text("upstream\n", encoding="utf-8")
        _git(seed, "add", "tracked.txt")
        _git(seed, "commit", "-m", "upstream")
        _git(seed, "push")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        _patch_real_pull(monkeypatch, local)

        result = _REAL_UPDATE_GIT_WITH_RECOVERY(1, 5, timeout=30)

        recovery_refs = _git(local, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads").splitlines()
        recovery_ref, recovery_head = next(
            line.split() for line in recovery_refs if line.startswith("refs/heads/update-dotfiles-recovery-")
        )
        recovery_branch = recovery_ref.removeprefix("refs/heads/")
        recovery_line = next(line for line in capsys.readouterr().err.splitlines() if f"git switch {recovery_branch}" in line)
        assert result == 0
        assert _git(local, "rev-parse", "HEAD") == _git(local, "rev-parse", "@{upstream}")
        assert recovery_head == original_head
        assert recovery_line.count(recovery_branch) == 1
        assert (local / "tracked.txt").read_text(encoding="utf-8") == "upstream\n"
        if dirty:
            saved = _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree")
            assert f"git stash apply --index {saved}" in recovery_line
            assert recovery_line.count(saved) == 1
            _assert_saved_changes_survive_gc(local, tmp_path)
        else:
            assert "git stash apply" not in recovery_line

    @pytest.mark.cpu_limit(
        1.0,
        reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.385秒。"),
    )
    @pytest.mark.parametrize(
        "untracked_name",
        [
            "untracked.txt",
            "日本語 space.txt",
            pytest.param(
                " 日本語 space\n改行.txt ",
                marks=pytest.mark.skipif(os.name == "nt", reason="Windowsのファイル名は改行と末尾空白を許可しない"),
            ),
        ],
    )
    def test_dirty_restore_conflict_keeps_recoverable_ref_and_clean_upstream(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, untracked_name: str
    ) -> None:
        local, seed, _remote = _create_git_pair(tmp_path)
        (local / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        (local / "staged.txt").write_text("staged\n", encoding="utf-8")
        (local / untracked_name).write_text("untracked\n", encoding="utf-8")
        _git(local, "add", "staged.txt")
        (seed / "tracked.txt").write_text("upstream\n", encoding="utf-8")
        _git(seed, "add", "tracked.txt")
        _git(seed, "commit", "-m", "upstream")
        _git(seed, "push")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        _patch_real_pull(monkeypatch, local)

        result = _REAL_UPDATE_GIT_WITH_RECOVERY(1, 5, timeout=30)

        worktree_refs = _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree").splitlines()
        stash_ref = next(ref for ref in worktree_refs if ref.startswith("refs/worktree/update-dotfiles-"))
        saved_paths = git_repository.run_git(
            local, "stash", "show", "--include-untracked", "--name-only", "-z", stash_ref
        ).stdout.split("\0")
        assert result == 0
        assert _git(local, "status", "--porcelain=v1") == ""
        assert _git(local, "rev-parse", "HEAD") == _git(local, "rev-parse", "@{upstream}")
        assert {"tracked.txt", "staged.txt", untracked_name} <= set(saved_paths)
        _assert_saved_changes_survive_gc(local, tmp_path, untracked_name=untracked_name)


@pytest.mark.usefixtures("real_stash_runtime")
class TestStashLifecycle:
    @pytest.mark.cpu_limit(
        1.0,
        reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.361秒。"),
    )
    @pytest.mark.parametrize("pull_code,cleanup_failure", [(0, False), (7, False), (0, True), (7, True)])
    def test_restored_changes_survive_cleanup_outcome(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        pull_code: int,
        cleanup_failure: bool,
    ) -> None:
        local, _seed, _remote = _create_git_pair(tmp_path)
        (local / "tracked.txt").write_text("unstaged\n", encoding="utf-8")
        (local / "staged.txt").write_text("staged\n", encoding="utf-8")
        _git(local, "add", "staged.txt")
        (local / "untracked.txt").write_text("untracked\n", encoding="utf-8")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
        monkeypatch.setattr(update_dotfiles_git, "update_git_with_recovery", _REAL_UPDATE_GIT_WITH_RECOVERY)
        monkeypatch.setattr(update_dotfiles_process, "run_git_pull", lambda *_args, **_kwargs: pull_code)
        monkeypatch.setattr(update_dotfiles, "_run_step", lambda *_args, **_kwargs: (0, ""))
        run_stash = update_dotfiles_stashing._run_worktree_stash

        def fail_drop(*arguments: str) -> subprocess.CompletedProcess[str] | None:
            if cleanup_failure and arguments[0] == "drop":
                return None
            return run_stash(*arguments)

        monkeypatch.setattr(update_dotfiles_stashing, "_run_worktree_stash", fail_drop)
        assert update_dotfiles.main() == (pull_code or int(cleanup_failure))
        assert (local / "tracked.txt").read_text(encoding="utf-8") == "unstaged\n"
        assert (local / "staged.txt").read_text(encoding="utf-8") == "staged\n"
        assert (local / "untracked.txt").read_text(encoding="utf-8") == "untracked\n"
        assert set(_git(local, "status", "--porcelain=v1").splitlines()) == {
            " M tracked.txt",
            "A  staged.txt",
            "?? untracked.txt",
        }
        refs = _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree", "refs/atk/worktree-stash").splitlines()
        assert len(refs) == (2 if cleanup_failure else 0)
        if cleanup_failure:
            diagnostic = capsys.readouterr().err
            ref = next(ref for ref in refs if ref.startswith("refs/worktree/"))
            assert "復元は成功" in diagnostic
            assert f"atk worktree-stash drop {ref}" in diagnostic
            assert run_stash("drop", ref) is not None
            assert _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree", "refs/atk/worktree-stash") == ""

    @pytest.mark.parametrize("rebasing", [False, True])
    def test_interrupted_pull_returns_uncommitted_changes(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, rebasing: bool
    ) -> None:
        local, seed, _remote = _create_git_pair(tmp_path)
        (local / "tracked.txt").write_text("local commit\n", encoding="utf-8")
        _git(local, "commit", "-am", "local")
        head = _git(local, "rev-parse", "HEAD")
        (seed / "tracked.txt").write_text("upstream\n", encoding="utf-8")
        _git(seed, "commit", "-am", "upstream")
        _git(seed, "push")
        (local / "staged.txt").write_text("staged\n", encoding="utf-8")
        _git(local, "add", "staged.txt")
        (local / "tracked.txt").write_text("unstaged\n", encoding="utf-8")
        (local / "日本語 space.txt").write_text("untracked\n", encoding="utf-8")
        before = _git(local, "status", "--porcelain=v1")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)

        def pull(*_args: object, **_kwargs: object) -> int:
            if rebasing:
                assert not update_dotfiles_process.run_git_change("pull", "--rebase")
            update_dotfiles_runtime.current_stage_title = "git pull"
            raise KeyboardInterrupt

        monkeypatch.setattr(update_dotfiles_process, "run_git_pull", pull)
        restore = update_dotfiles_stashing.restore_worktree

        def restore_during_second_interrupt(ref: str) -> bool:
            signal.raise_signal(signal.SIGINT)
            return restore(ref)

        monkeypatch.setattr(update_dotfiles_stashing, "restore_worktree", restore_during_second_interrupt)

        with pytest.raises(KeyboardInterrupt):
            _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30)

        assert update_dotfiles_runtime.current_stage_title == "git pull"
        assert _git(local, "status", "--porcelain=v1") == before
        assert (local / "tracked.txt").read_text(encoding="utf-8") == "unstaged\n"
        assert _git(local, "rev-parse", "HEAD") == head
        assert _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree", "refs/atk/worktree-stash") == ""

    @pytest.mark.parametrize("stage", ["save", "restore"])
    def test_interrupt_outside_the_pull_keeps_uncommitted_changes_in_the_worktree(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, stage: str
    ) -> None:
        """退避か復元の間のCtrl+Cは、変更を作業ツリーへ戻してから届く。  pyfltr: allow-comment"""
        local, _seed, _remote = _create_git_pair(tmp_path)
        (local / "tracked.txt").write_text("unstaged\n", encoding="utf-8")
        (local / "日本語 space.txt").write_text("untracked\n", encoding="utf-8")
        before = _git(local, "status", "--porcelain=v1")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        monkeypatch.setattr(update_dotfiles_process, "run_git_pull", lambda *_args, **_kwargs: 0)
        run_stash = update_dotfiles_stashing._run_worktree_stash
        restore = update_dotfiles_stashing.restore_worktree

        def interrupted_stash(*arguments: str) -> subprocess.CompletedProcess[str] | None:
            result = run_stash(*arguments)
            if arguments[0] == stage:
                signal.raise_signal(signal.SIGINT)
            return result

        def interrupted_restore(ref: str) -> bool:
            if stage == "restore":
                signal.raise_signal(signal.SIGINT)
            return restore(ref)

        monkeypatch.setattr(update_dotfiles_stashing, "_run_worktree_stash", interrupted_stash)
        monkeypatch.setattr(update_dotfiles_stashing, "restore_worktree", interrupted_restore)

        with pytest.raises(KeyboardInterrupt):
            _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30)

        assert _git(local, "status", "--porcelain=v1") == before
        assert _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree", "refs/atk/worktree-stash") == ""

    @pytest.mark.parametrize("command", ["stash", "rebase", "checkout"])
    def test_interrupt_after_failed_pull_restores_or_guides(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], command: str
    ) -> None:
        """取得の失敗後の復元と競合の回復は、間に中断が届いても最後まで行う。  pyfltr: allow-comment"""
        local, seed, _remote = _create_git_pair(tmp_path)
        conflicting = command != "stash"
        if conflicting:
            (local / "tracked.txt").write_text("local commit\n", encoding="utf-8")
            _git(local, "commit", "-am", "local")
            (seed / "tracked.txt").write_text("upstream\n", encoding="utf-8")
            _git(seed, "commit", "-am", "upstream")
            _git(seed, "push")
        (local / "tracked.txt").write_text("unstaged\n", encoding="utf-8")
        before = _git(local, "status", "--porcelain=v1")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        change = update_dotfiles_process.run_git_change
        interrupted: list[str] = []

        def pull(*_args: object, **_kwargs: object) -> int:
            assert not conflicting or not change("pull", "--rebase")
            return 1

        def interrupted_change(*arguments: str) -> bool:
            if arguments[0] == command:
                interrupted.append(command)
                signal.raise_signal(signal.SIGINT)
            return change(*arguments)

        monkeypatch.setattr(update_dotfiles_process, "run_git_pull", pull)
        monkeypatch.setattr(update_dotfiles_process, "run_git_change", interrupted_change)

        with pytest.raises(KeyboardInterrupt):
            _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30)

        assert interrupted == [command]
        if conflicting:
            assert _git(local, "status", "--porcelain=v1") == ""
            assert _git(local, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")
            saved = _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree")
            assert f"git stash apply --index {saved}" in capsys.readouterr().err
        else:
            assert _git(local, "status", "--porcelain=v1") == before

    @pytest.mark.windows
    @pytest.mark.parametrize("origin", ["restore-conflict", "drop-failure", "reclaim-failure"])
    def test_left_backup_is_announced_then_deleted_after_retention(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], origin: str
    ) -> None:
        local, _seed, _remote = _create_git_pair(tmp_path)
        (local / "tracked.txt").write_text("unsaved\n", encoding="utf-8")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        created = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=8)
        clock = types.SimpleNamespace(
            time_ns=lambda: int(created.timestamp() * 1e9), monotonic=time.monotonic, sleep=time.sleep
        )
        monkeypatch.setattr(update_dotfiles_git, "time", clock)
        run_stash = update_dotfiles_stashing._run_worktree_stash

        def pull(*_args: object, **_kwargs: object) -> int:
            if origin == "reclaim-failure":
                raise update_dotfiles_process.GitReclaimError("残ったgitを回収できない")
            if origin == "restore-conflict":
                (local / "tracked.txt").write_text("復元を拒否する変更\n", encoding="utf-8")
            return 0

        def stash(*arguments: str) -> subprocess.CompletedProcess[str] | None:
            return None if origin == "drop-failure" and arguments[0] == "drop" else run_stash(*arguments)

        monkeypatch.setattr(update_dotfiles_process, "run_git_pull", pull)
        monkeypatch.setattr(update_dotfiles_stashing, "_run_worktree_stash", stash)
        if origin == "reclaim-failure":
            with pytest.raises(update_dotfiles_process.GitReclaimError):
                _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30)
        else:
            _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30)
        left = _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree/", "refs/heads/update-dotfiles-*")
        assert left
        guidance = capsys.readouterr().err
        if origin == "reclaim-failure":
            assert f"git stash apply --index {left}" in guidance

        assert update_dotfiles_stash.sweep(cwd=local, now=created) == 0
        assert "から7日で自動削除" in capsys.readouterr().out
        assert _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree/", "refs/heads/update-dotfiles-*") == left

        monkeypatch.setattr(update_dotfiles_git, "time", time)
        monkeypatch.setattr(update_dotfiles_process, "run_git_pull", lambda *_args, **_kwargs: 0)
        monkeypatch.setattr(update_dotfiles_stashing, "_run_worktree_stash", run_stash)
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0

        assert "通知から7日を過ぎた退避" in capsys.readouterr().out
        assert not _git(local, "for-each-ref", "refs/worktree/", "refs/atk/worktree-stash/")
        branches = _git(local, "for-each-ref", "--format=%(refname)", "refs/heads/update-dotfiles-*")
        assert branches.splitlines() == [ref for ref in left.splitlines() if ref.startswith("refs/heads/")]


@pytest.mark.usefixtures("real_stash_runtime")
class TestMiseLockDiscard:
    def test_mise_lock_only_change_is_discarded_without_stash(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """`mise.lock`だけの差分では退避用refを作成せず、更新後の`mise.lock`が上流と一致する。"""
        local, seed, _remote = _create_git_pair(tmp_path)
        _track_mise_lock(local, seed)
        (local / "mise.lock").write_text("rewritten by mise\n", encoding="utf-8")
        _git(local, "add", "mise.lock")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        _patch_real_pull(monkeypatch, local)

        result = _REAL_UPDATE_GIT_WITH_RECOVERY(1, 5, timeout=30)

        assert result == 0
        assert _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree") == ""
        assert _git(local, "status", "--porcelain=v1") == ""
        assert (local / "mise.lock").read_text(encoding="utf-8") == "lock v2\n"
        assert "未コミット内容" not in capsys.readouterr().out

    def test_other_changes_are_stashed_and_restored_without_mise_lock(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        local, seed, _remote = _create_git_pair(tmp_path)
        _track_mise_lock(local, seed)
        (local / "mise.lock").write_text("rewritten by mise\n", encoding="utf-8")
        (local / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        (local / "staged.txt").write_text("staged\n", encoding="utf-8")
        _git(local, "add", "staged.txt")
        (local / "untracked.txt").write_text("untracked\n", encoding="utf-8")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        _patch_real_pull(monkeypatch, local)

        result = _REAL_UPDATE_GIT_WITH_RECOVERY(1, 5, timeout=30)

        assert _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree", "refs/atk/worktree-stash") == ""
        assert result == 0
        assert (local / "mise.lock").read_text(encoding="utf-8") == "lock v2\n"
        assert (local / "tracked.txt").read_text(encoding="utf-8") == "dirty\n"
        assert (local / "untracked.txt").read_text(encoding="utf-8") == "untracked\n"
        status = _git(local, "status", "--porcelain=v1").splitlines()
        assert "A  staged.txt" in status
        assert not [line for line in status if line.endswith("mise.lock")]

    @staticmethod
    def _track_generated_manifest(
        local: pathlib.Path,
        seed: pathlib.Path,
        v1: str = '{"v": 1}\n',
        v2: str = '{"v": 2}\n',
    ) -> pathlib.Path:
        manifest = pathlib.Path("agent-toolkit/.mcp.codex.json")
        (seed / manifest).parent.mkdir(parents=True, exist_ok=True)
        (seed / manifest).write_text(v1, encoding="utf-8")
        _git(seed, "add", manifest.as_posix())
        _git(seed, "commit", "-m", "add generated codex mcp")
        _git(seed, "push")
        _git(local, "pull", "--quiet")
        (seed / manifest).write_text(v2, encoding="utf-8")
        _git(seed, "add", manifest.as_posix())
        _git(seed, "commit", "-m", "update generated codex mcp")
        _git(seed, "push")
        return manifest

    def test_generated_manifest_only_is_discarded_without_stash_or_conflict(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        local, seed, _remote = _create_git_pair(tmp_path)
        manifest = self._track_generated_manifest(
            local,
            seed,
            v1='{"mcpServers": {"agents_server": {"env": {"OLD": "1"}}}}\n',
            v2='{"mcpServers": {"agents_server": {"env": {"NEW": "2"}}}}\n',
        )

        (local / manifest).write_text('{"mcpServers": {"agents_server": {"env": {"REWRITTEN": "0"}}}}\n', encoding="utf-8")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        _patch_real_pull(monkeypatch, local)

        result = _REAL_UPDATE_GIT_WITH_RECOVERY(1, 5, timeout=30)

        captured = capsys.readouterr()
        assert result == 0
        assert _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree") == ""
        assert _git(local, "for-each-ref", "--format=%(refname)", "refs/heads/update-dotfiles-recovery-*") == ""
        assert _git(local, "status", "--porcelain=v1") == ""
        assert (local / manifest).read_text(encoding="utf-8") == '{"mcpServers": {"agents_server": {"env": {"NEW": "2"}}}}\n'
        assert "未コミット内容の復元に失敗" not in captured.err
        assert "競合から回復" not in captured.err

    def test_other_changes_are_stashed_and_restored_without_generated_manifest(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        local, seed, _remote = _create_git_pair(tmp_path)
        manifest = self._track_generated_manifest(local, seed)

        (local / manifest).write_text('{"v": 0}\n', encoding="utf-8")
        (local / "tracked.txt").write_text("user edit\n", encoding="utf-8")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        _patch_real_pull(monkeypatch, local)

        result = _REAL_UPDATE_GIT_WITH_RECOVERY(1, 5, timeout=30)

        assert result == 0
        assert _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree", "refs/atk/worktree-stash") == ""
        assert (local / manifest).read_text(encoding="utf-8") == '{"v": 2}\n'
        assert (local / "tracked.txt").read_text(encoding="utf-8") == "user edit\n"

    def test_published_head_discards_generated_manifest_change(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        local, seed, _remote = _create_git_pair(tmp_path)
        manifest = self._track_generated_manifest(local, seed)
        published = _git(seed, "rev-parse", "HEAD")
        _git(local, "fetch", "origin")

        (local / manifest).write_text('{"v": 0}\n', encoding="utf-8")
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)

        result = _REAL_UPDATE_GIT_WITH_RECOVERY(1, 5, timeout=30, published_head=published)

        assert result == 0
        assert _git(local, "rev-parse", "HEAD") == published
        assert (local / manifest).read_text(encoding="utf-8") == '{"v": 2}\n'
        assert _git(local, "status", "--porcelain=v1") == ""

    def test_tracked_output_targets_cover_all_generated_manifest_outputs(self) -> None:
        from pytools._internal import codex_plugin_manifests

        root = pathlib.Path(__file__).resolve().parent.parent
        outputs = {path.as_posix() for path in codex_plugin_manifests._outputs(root)}
        optional = {path.as_posix() for path in codex_plugin_manifests.OPTIONAL_TARGETS}
        tracked = {path.as_posix() for path in codex_plugin_manifests.TRACKED_OUTPUT_TARGETS}
        runtime_targets = set(update_dotfiles_runtime.GENERATED_MANIFESTS)
        assert runtime_targets == tracked
        assert outputs <= runtime_targets
        assert optional <= runtime_targets


@pytest.mark.parametrize(
    "state,command",
    [
        ("MERGE_HEAD", "merge"),
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
        ("sequencer", "cherry-pick"),
    ],
)
def test_update_pending_operation_explains_completion_and_abort(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    sync_report_path: pathlib.Path,
    state: str,
    command: str,
) -> None:
    """操作状態による見送りが作業を保持し、手動の完了・中止手順を保存する。"""
    local, _seed, _remote = _create_git_pair(tmp_path)
    _prepare_dirty(local)
    before = _dirty_snapshot(local)
    (local / ".git" / state).touch()
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    monkeypatch.setattr(update_dotfiles_git, "update_git_with_recovery", _REAL_UPDATE_GIT_WITH_RECOVERY)
    assert update_dotfiles.main() == 1
    assert _dirty_snapshot(local) == before
    report = json.loads(sync_report_path.read_text(encoding="utf-8"))
    for text in ("git status", f"git {command}", "--continue", "--abort"):
        assert text in report["stderr_tail"]
        assert text in update_dotfiles_runtime.LOG_PATH.read_text(encoding="utf-8")


@pytest.mark.cpu_limit(
    1.0,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.400秒。"),
)
@pytest.mark.usefixtures("real_stash_runtime")
@pytest.mark.parametrize("pull_code", [0, 7])
def test_update_restore_overwrite_refusal_records_recovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    sync_report_path: pathlib.Path,
    pull_code: int,
) -> None:
    """実Gitの上書き拒否から、保存ログと失敗同期結果で診断・退避先へ到達できる。"""
    local, _seed, _remote = _create_git_pair(tmp_path)
    (local / "tracked.txt").write_text("保存対象\n", encoding="utf-8")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    monkeypatch.setattr(update_dotfiles_git, "update_git_with_recovery", _REAL_UPDATE_GIT_WITH_RECOVERY)
    monkeypatch.setattr(update_dotfiles, "_run_step", lambda *_args, **_kwargs: (0, ""))

    def overwrite(*_args: object, **_kwargs: object) -> int:
        (local / "tracked.txt").write_text("復元を拒否する変更\n", encoding="utf-8")
        return pull_code

    monkeypatch.setattr(update_dotfiles_process, "run_git_pull", overwrite)
    assert update_dotfiles.main() == (pull_code or 1)
    assert (local / "tracked.txt").read_text(encoding="utf-8") == "復元を拒否する変更\n"
    ref = _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree").splitlines()[0]
    log = update_dotfiles_runtime.LOG_PATH.read_text(encoding="utf-8")
    assert f"git stash apply --index {ref}: exit=1" in log
    assert "would be overwritten" in log
    assert "復元に失敗" in log
    assert "変更の採否がユーザーにしか決められない競合は、退避を保持したまま判断を求める" in log
    assert f"git stash apply --index {ref}" in log
    report = json.loads(sync_report_path.read_text(encoding="utf-8"))
    assert "would be overwritten" in report["stderr_tail"]
    assert "復元に失敗" in report["stderr_tail"]
    assert ref in report["stderr_tail"]
    assert not _git(local, "for-each-ref", "refs/heads/update-dotfiles-recovery-*")


@pytest.mark.usefixtures("real_stash_runtime")
@pytest.mark.parametrize("already_applied", [False, True], ids=["initial", "resume"])
def test_published_head_stops_before_unverified_successor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, already_applied: bool
) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    (seed / "tracked.txt").write_text("公開A\n", encoding="utf-8")
    published = git_repository.commit_all(seed, "公開A")
    _git(seed, "push")
    _git(local, "fetch", "origin")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    if already_applied:
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10, published_head=published) == 0

    (seed / "tracked.txt").write_text("公開B\n", encoding="utf-8")
    successor = git_repository.commit_all(seed, "公開B")
    _git(seed, "push")
    _git(local, "fetch", "origin")

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10, published_head=published) == 0
    assert _git(local, "rev-parse", "HEAD") == published
    assert (local / "tracked.txt").read_text(encoding="utf-8") == "公開A\n"
    assert _git(local, "status", "--porcelain") == ""

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10, published_head=successor) == 0
    assert _git(local, "rev-parse", "HEAD") == successor
    assert (local / "tracked.txt").read_text(encoding="utf-8") == "公開B\n"


@pytest.mark.usefixtures("real_stash_runtime")
def test_published_head_guides_fetch_of_missing_commit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    previous = _git(local, "rev-parse", "HEAD")
    (seed / "tracked.txt").write_text("公開A\n", encoding="utf-8")
    published = git_repository.commit_all(seed, "公開A")
    _git(seed, "push")
    _git(local, "config", "remote.origin.promisor", "true")
    object_count = _git(local, "count-objects", "-v")
    trace = tmp_path / "published-head.trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10, published_head=published) == 1
    guidance = capsys.readouterr().err
    assert f"対象checkoutで公開OID（{published}）が未解決" in guidance
    assert "git fetch" in guidance
    trace_text = trace.read_text(encoding="utf-8")
    assert "rev-list" in trace_text
    assert " fetch " not in trace_text
    assert "upload-pack" not in trace_text
    assert _git(local, "count-objects", "-v") == object_count
    assert _git(local, "rev-parse", "HEAD") == previous
    assert _git(local, "rev-parse", "@{upstream}") == previous
    assert _git(local, "status", "--porcelain") == ""

    _git(local, "fetch", "origin")
    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10, published_head=published) == 0
    assert _git(local, "rev-parse", "HEAD") == published


@pytest.mark.usefixtures("real_stash_runtime")
def test_published_head_guides_unresolved_upstream(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    local, _seed, _remote = _create_git_pair(tmp_path)
    published = _git(local, "rev-parse", "HEAD")
    _git(local, "branch", "--unset-upstream")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10, published_head=published) == 1
    guidance = capsys.readouterr().err
    assert "追跡先の取得済みOIDが未解決" in guidance
    assert "git branch -vv" in guidance
    assert "git fetch" in guidance
    assert _git(local, "rev-parse", "HEAD") == published
    assert _git(local, "status", "--porcelain") == ""


@pytest.mark.usefixtures("real_stash_runtime")
def test_published_head_refuses_commit_outside_upstream(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    previous = _git(local, "rev-parse", "HEAD")
    _git(seed, "switch", "-c", "other")
    (seed / "tracked.txt").write_text("追跡先に無い公開\n", encoding="utf-8")
    outside = git_repository.commit_all(seed, "追跡先に無い公開")
    _git(seed, "push", "origin", "other")
    _git(local, "fetch", "origin")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10, published_head=outside) == 1
    guidance = capsys.readouterr().err
    assert f"公開OID（{outside}）を含まない" in guidance
    assert "git fetch" in guidance
    assert "分岐していれば" in guidance
    assert _git(local, "rev-parse", "HEAD") == previous
    assert _git(local, "status", "--porcelain") == ""


@pytest.mark.usefixtures("real_stash_runtime")
def test_published_head_keeps_head_ahead_of_published(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    (seed / "tracked.txt").write_text("公開A\n", encoding="utf-8")
    published = git_repository.commit_all(seed, "公開A")
    _git(seed, "push")
    _git(local, "fetch", "origin")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10, published_head=published) == 0
    (local / "tracked.txt").write_text("push前の統合\n", encoding="utf-8")
    ahead = git_repository.commit_all(local, "push前の統合")

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10, published_head=published) == 0
    assert _git(local, "rev-parse", "HEAD") == ahead
    assert (local / "tracked.txt").read_text(encoding="utf-8") == "push前の統合\n"
    assert _git(local, "status", "--porcelain") == ""

    (seed / "tracked.txt").write_text("公開B\n", encoding="utf-8")
    diverged = git_repository.commit_all(seed, "公開B")
    _git(seed, "push")
    _git(local, "fetch", "origin")
    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=10, published_head=diverged) == 1
    assert _git(local, "rev-parse", "HEAD") == ahead
