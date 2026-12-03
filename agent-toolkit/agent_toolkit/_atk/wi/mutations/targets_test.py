import contextlib
import pathlib
import subprocess
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add as wi_add
from agent_toolkit._atk.wi import background_sync, repo, user_comment
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._atk.wi.mutations import targets as mutation_targets
from agent_toolkit._atk.wi.mutations import transitions as mutation_transitions
from agent_toolkit._common import process_tree
from agent_toolkit._testing import git_repository, isolation
from agent_toolkit._testing.wi_mutations_support import (
    _disable_convert_git,
    _disable_transition_git,
    _edit_plan_args,
    _init_notes_with_origin,
    _write_convert_awi,
)
from agent_toolkit.atk_test import (
    _FIXED_DT,
    _GitCall,
    _make_subprocess_fake,
    _setup_notes,
    _write_awi_file,
)

_AGENT_ENVIRONMENT_VARIABLES = ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT")
_USER_COMMENT_ERROR = "失敗: " + user_comment.AGENT_USER_COMMENT_EDIT_ERROR


def test_add_empty_awi_keeps_detailed_rejection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    body_file = tmp_path / "body.md"
    body_file.write_text("-", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            ["wi", "add", "--target-repo", "github.com/example/foo", "--body-file", str(body_file)],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "空文字・空白のみ・箇条書きマーカー単独文字" in captured.err
    assert "該当メッセージの先頭: -" in captured.err


def test_remove_rejected_entry_content_conflict_preserves_terminal_result(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    rejected = _write_awi_file(notes, "entry.md")
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="reject", filenames=["entry.md"], now=_FIXED_DT)
    before = rejected.read_text(encoding="utf-8")
    rejected.write_text(before + "\n外部追記\n", encoding="utf-8")
    current = rejected.read_bytes()

    with pytest.raises(RuntimeError, match="編集中に他プロセスが対象を変更しました"):
        mutation_transitions.transition_entries(
            notes,
            action="remove",
            filenames=["entry.md"],
            state="rejected",
            now=_FIXED_DT,
            expected_content=before,
        )

    assert rejected.read_bytes() == current
    assert "## 処理結果" in rejected.read_text(encoding="utf-8")


def test_remove_rejects_changed_and_unreadable_expected_content(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """確認後の内容変更とUTF-8読取り不能を競合として削除しない。"""
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(_wi_sync, "repo_lock", lambda *_args, **_kwargs: contextlib.nullcontext())
    monkeypatch.setattr(_wi_sync, "push_pending_commits", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    original = "---\nstate: inbox\ntype: awi\n---\n\n確認時本文\n"

    changed = notes / "2026/10/changed.md"
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text(original.replace("確認時", "外部更新後"), encoding="utf-8")
    with pytest.raises(RuntimeError, match="編集中に他プロセスが対象を変更しました"):
        mutation_transitions.transition_entries(
            notes,
            action="remove",
            filenames=[changed.name],
            now=_FIXED_DT,
            state="inbox",
            expected_content=original,
        )
    assert changed.exists()

    pull_changed = notes / "2026/10/pull-changed.md"
    pull_changed.write_text(original, encoding="utf-8")

    def update_during_pull(_path: pathlib.Path) -> None:
        pull_changed.write_text(original.replace("確認時", "pull後"), encoding="utf-8")

    monkeypatch.setattr(_wi_sync, "pull", update_during_pull)
    with pytest.raises(RuntimeError, match="編集中に他プロセスが対象を変更しました"):
        mutation_transitions.transition_entries(
            notes,
            action="remove",
            filenames=[pull_changed.name],
            now=_FIXED_DT,
            state="inbox",
            expected_content=original,
        )
    assert pull_changed.read_text(encoding="utf-8").endswith("pull後本文\n")

    unreadable = notes / "2026/10/unreadable.md"
    unreadable.write_bytes(b"\xff")
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    with pytest.raises(RuntimeError, match="編集中に他プロセスが対象を変更しました"):
        mutation_transitions.transition_entries(
            notes,
            action="remove",
            filenames=[unreadable.name],
            now=_FIXED_DT,
            state="inbox",
            expected_content=original,
        )
    assert unreadable.exists()


def test_set_dependencies_cli_rejects_cycle(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """直接CLI呼び出しも循環拒否をユーザー向け終了状態へ変換する。"""
    notes = _setup_notes(tmp_path)
    first = _write_convert_awi(notes, "first.md")
    _write_convert_awi(notes, "second.md")
    first.write_text(
        first.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [second.md]\n"),
        encoding="utf-8",
    )
    _disable_convert_git(monkeypatch)

    with pytest.raises(SystemExit) as captured:
        atk.main(
            ["wi", "set-dependencies", "second.md", "--depends-on", "first.md", "--target-repo", "github.com/example/foo"],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert captured.value.code == 1
    err = capsys.readouterr().err
    assert "循環する依存" in err
    # 受信側が外す依存先を特定できるよう、循環する依存先の並びと確認に使うコマンドを示すこと。
    assert "second.md → first.md → second.md" in err
    next_actions = [line for line in err.splitlines() if line.startswith("次の操作: ")]
    assert len(next_actions) == 1
    assert "atk wi show first.md" in next_actions[0]
    assert "--depends-on" in next_actions[0]


class TestAdoptMultiple:
    def test_multiple_files_adopted_single_commit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        _write_awi_file(notes, "fb-002.md")
        _write_awi_file(notes, "fb-003.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt", "fb-001.md", "fb-002.md", "fb-003.md"], home=tmp_path)

        assert exc_info.value.code == 0
        for filename in ("fb-001.md", "fb-002.md", "fb-003.md"):
            assert "state: adopted" in (notes / "2026" / "10" / filename).read_text(encoding="utf-8")

        commit_cmds = [c["cmd"] for c in git_calls if "commit" in c["cmd"]]
        assert len(commit_cmds) == 1
        assert "chore: process 3 entries (adopted)" in commit_cmds[0]


class _RealSyncEnvironment:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, filenames: tuple[str, ...]) -> None:
        monkeypatch.setattr(repo, "detect_current_repo_id", lambda: None)
        self.tmp_path = tmp_path
        self.home = tmp_path / "first"
        self.home.mkdir()
        self.notes = _setup_notes(self.home)
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(self.notes))
        for state in ("processing", "adopted", "rejected"):
            (self.notes / state).mkdir()
        for filename in filenames:
            _write_awi_file(self.notes, filename)
        self.remote = tmp_path / "origin.git"
        _init_notes_with_origin(self.notes, self.remote)
        self.workers: list[subprocess.Popen] = []
        self.before_launch: Callable[[], object] | None = None
        owner = self
        real_popen = subprocess.Popen

        class RecordingPopen(real_popen):  # type: ignore[misc,valid-type]
            def __init__(self, args, *popen_args, **popen_kwargs) -> None:
                is_worker = isinstance(args, list) and background_sync.__name__ in args
                if is_worker and owner.before_launch is not None:
                    owner.before_launch()
                super().__init__(args, *popen_args, **popen_kwargs)
                if is_worker:
                    owner.workers.append(self)

        monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
        isolation.allow_owned_background_sync(monkeypatch, tmp_path)

    def clone_second(self) -> pathlib.Path:
        second_home = self.tmp_path / "second"
        second_home.mkdir()
        second_notes = second_home / "private-notes"
        git_repository.run_git(self.tmp_path, "clone", "--branch", "main", str(self.remote), str(second_notes))
        for key, value in (("user.name", "queue-test"), ("user.email", "queue-test@example.invalid")):
            git_repository.run_git(second_notes, "config", key, value)
        return second_notes

    def local_head(self) -> str:
        return git_repository.run_git(self.notes, "rev-parse", "HEAD").stdout.strip()

    def remote_head(self) -> str:
        return git_repository.run_git(
            self.tmp_path, "--git-dir", str(self.remote), "rev-parse", "refs/heads/main"
        ).stdout.strip()

    def run_transition(self, *args: str) -> list[subprocess.Popen]:
        started = len(self.workers)
        with pytest.raises(SystemExit) as exit_info:
            atk.main(["wi", *args], home=self.home, now=_FIXED_DT)
        assert exit_info.value.code == 0
        return self.workers[started:]

    def wait_for_sync(self, launched: list[subprocess.Popen], *, timeout: float = 5) -> None:
        assert len(launched) == 1, f"同期workerが起動していない: {len(launched)}件"
        try:
            returncode = launched[0].wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            residual = process_tree.stop_process_tree(launched[0])
            pytest.fail(f"同期workerが完了しなかった（回収後の残存: {residual}）: {background_sync.read_status(self.notes)}")
        assert returncode == 0, f"同期workerが異常終了した: {returncode}"
        status = background_sync.read_status(self.notes)
        assert status.get("state") == "synced", f"同期後の状態が不正: {status}"
        assert self.local_head() == self.remote_head(), f"同期完了後もrefが不一致: {status}"

    def assert_entry_state(self, filename: str, state: str) -> None:
        text = (self.notes / "2026/10" / filename).read_text(encoding="utf-8")
        assert f"state: {state}\n" in text, f"同期完了後の本文が不正: {filename}はstate: {state}でない"

    def assert_history(self, subjects: list[str]) -> None:
        actual = git_repository.run_git(self.notes, "log", f"-{len(subjects)}", "--format=%s").stdout.splitlines()
        assert actual == subjects, f"同期完了後の履歴が不正: {actual}"


class TestSkipPush:
    @pytest.mark.parametrize("action", ["adopt", "reject"])
    def test_skip_push_commits_without_push_and_reports_result(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        action: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", action, "fb-001.md", "--skip-push"], home=tmp_path)

        assert exc_info.value.code == 0
        commands = [call["cmd"] for call in git_calls]
        assert any(command[:2] == ["git", "add"] for command in commands)
        assert any(command[:2] == ["git", "commit"] for command in commands)
        assert ["git", "push"] not in commands
        captured = capsys.readouterr()
        expected_state = "adopted" if action == "adopt" else "rejected"
        assert f"成功: 1件を{expected_state}へ移した" in captured.out
        assert not captured.err

    def test_default_adopt_schedules_push_without_skip_note(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))
        scheduled: list[pathlib.Path] = []
        monkeypatch.setattr(background_sync, "schedule", scheduled.append)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt", "fb-001.md"], home=tmp_path)

        assert exc_info.value.code == 0
        commands = [call["cmd"] for call in git_calls]
        assert ["git", "push"] not in commands
        assert scheduled == [notes]
        assert "--skip-push" not in capsys.readouterr().err

    def test_pending_commits_are_scheduled_by_following_normal_transition(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        _write_awi_file(notes, "fb-002.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))
        scheduled: list[pathlib.Path] = []
        monkeypatch.setattr(background_sync, "schedule", scheduled.append)

        with pytest.raises(SystemExit) as first_exc_info:
            atk.main(["wi", "adopt", "fb-001.md", "--skip-push"], home=tmp_path)
        assert first_exc_info.value.code == 0
        capsys.readouterr()

        with pytest.raises(SystemExit) as second_exc_info:
            atk.main(["wi", "reject", "fb-002.md"], home=tmp_path)
        assert second_exc_info.value.code == 0
        commands = [call["cmd"] for call in git_calls]
        assert sum(command[:4] == ["git", "commit", "-m", "chore: process 1 entry (adopted)"] for command in commands) == 1
        assert sum(command[:4] == ["git", "commit", "-m", "chore: process 1 entry (rejected)"] for command in commands) == 1
        assert commands.count(["git", "push"]) == 0
        assert scheduled == [notes]
        assert "--skip-push" not in capsys.readouterr().err

    def test_commit_pushes_clean_ahead_repository(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        (notes / "base.txt").write_text("base\n", encoding="utf-8")
        remote = tmp_path / "origin.git"
        _init_notes_with_origin(notes, remote)
        (notes / "pending.txt").write_text("pending\n", encoding="utf-8")
        git_repository.run_git(notes, "add", "pending.txt")
        git_repository.run_git(notes, "commit", "-m", "pending")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "commit"], home=tmp_path)

        assert exc_info.value.code == 0
        local_head = git_repository.run_git(notes, "rev-parse", "HEAD").stdout.strip()
        remote_head = git_repository.run_git(tmp_path, "--git-dir", str(remote), "rev-parse", "refs/heads/main").stdout.strip()
        assert local_head == remote_head
        output = capsys.readouterr().out
        assert "外部編集の差分は無い" in output
        assert "1件のcommitをpushした" in output

    @pytest.mark.usefixtures("leaf_git_commands")
    @pytest.mark.cpu_limit(
        2.5,
        reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大1.429秒。"),
    )
    def test_real_git_transitions_push_and_recover_after_remote_advances(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        env = _RealSyncEnvironment(monkeypatch, tmp_path, ("default-adopt.md", "default-reject.md", "skip.md", "following.md"))
        notes = env.notes
        second_notes = env.clone_second()

        env.wait_for_sync(env.run_transition("adopt", "default-adopt.md"))
        env.assert_entry_state("default-adopt.md", "adopted")

        env.wait_for_sync(env.run_transition("reject", "default-reject.md"))
        env.assert_entry_state("default-reject.md", "rejected")

        git_repository.run_git(second_notes, "pull", "--ff-only")
        (notes / "pending.txt").write_text("pending\n", encoding="utf-8")
        git_repository.run_git(notes, "add", "pending.txt")
        git_repository.run_git(notes, "commit", "-m", "pending")
        pending_head = env.local_head()
        remote_before_skip = env.remote_head()

        assert not env.run_transition("adopt", "skip.md", "--skip-push")
        assert env.remote_head() == remote_before_skip
        assert env.local_head() != env.remote_head()
        assert git_repository.run_git(notes, "merge-base", "--is-ancestor", pending_head, "HEAD", check=False).returncode == 0
        env.assert_history(["chore: process 1 entry (adopted)", "pending"])

        (second_notes / "remote-update.txt").write_text("remote update\n", encoding="utf-8")
        git_repository.run_git(second_notes, "add", "remote-update.txt")
        git_repository.run_git(second_notes, "commit", "-m", "remote update")
        git_repository.run_git(second_notes, "push")
        remote_update_head = git_repository.run_git(second_notes, "rev-parse", "HEAD").stdout.strip()

        env.wait_for_sync(env.run_transition("reject", "following.md"))
        assert (
            git_repository.run_git(notes, "merge-base", "--is-ancestor", remote_update_head, "HEAD", check=False).returncode
            == 0
        )
        env.assert_entry_state("skip.md", "adopted")
        env.assert_entry_state("following.md", "rejected")

    @pytest.mark.usefixtures("leaf_git_commands")
    @pytest.mark.cpu_limit(
        2.5,
        reason=("実Gitの状態・履歴を使う結合境界。同期workerの停止点を排他ロックで制御する。"),
    )
    def test_sync_wait_requires_worker_completion_even_when_refs_match(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        env = _RealSyncEnvironment(monkeypatch, tmp_path, ("held.md", "released.md"))
        notes = env.notes
        held_lock = _wi_sync.repo_lock(notes, timeout=0)

        # workerを同期の最初のロック取得で止める。  # pyfltr: allow-comment
        env.before_launch = held_lock.acquire
        try:
            launched = env.run_transition("adopt", "held.md")
            env.before_launch = None
            assert len(launched) == 1
            # 試験のGit操作でrefだけを一致させる。  # pyfltr: allow-comment
            git_repository.run_git(notes, "push", "origin", "HEAD:main")
            assert env.local_head() == env.remote_head()
            assert launched[0].poll() is None
            with pytest.raises(pytest.fail.Exception, match="同期workerが完了しなかった"):
                env.wait_for_sync(launched, timeout=0.2)
            assert launched[0].poll() is not None
        finally:
            env.before_launch = None
            if held_lock.is_locked:
                held_lock.release(force=True)

        env.wait_for_sync(env.run_transition("reject", "released.md"))
        env.assert_entry_state("released.md", "rejected")
        env.assert_history(["chore: process 1 entry (rejected)", "chore: process 1 entry (adopted)"])
        with pytest.raises(AssertionError, match="同期完了後の本文が不正"):
            env.assert_entry_state("released.md", "adopted")
        with pytest.raises(AssertionError, match="同期完了後の履歴が不正"):
            env.assert_history(["chore: process 1 entry (adopted)", "chore: process 1 entry (rejected)"])

    def test_skip_push_without_remote_does_not_report_note(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls, has_upstream=False))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt", "fb-001.md", "--skip-push"], home=tmp_path)

        assert exc_info.value.code == 0
        assert ["git", "push"] not in [call["cmd"] for call in git_calls]
        assert "未pushのcommit" not in capsys.readouterr().err


def test_edit_cli_rejects_removed_plan_file_option_without_changes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    filename = "20260827-000000-001.md"
    source = _write_awi_file(notes, filename)
    source.write_text(source.read_text(encoding="utf-8").replace("state: inbox", "state: hold"), encoding="utf-8")
    plan_base = "a" * 40
    current_head = "b" * 40
    plan = tmp_path / "main-plan.md"
    plan.write_text(
        f"# 計画\n\n## 概要\n\n### 計画メタ情報\n\n- ベースコミット: `{plan_base}`\n\n## 提示素材\n\n- {filename}\n",
        encoding="utf-8",
    )
    _disable_transition_git(monkeypatch)
    worktree = tmp_path / "target-worktree"
    worktree.mkdir()
    monkeypatch.setattr(
        wi_add,  # pylint: disable=protected-access
        "resolve_add_target",
        lambda _value: ("github.com/example/foo", worktree),
    )
    monkeypatch.setattr(mutation_targets, "_local_worktree_repo_id", lambda _path: "github.com/example/foo")
    monkeypatch.setattr(wi_add, "resolve_head_commit", lambda _path: current_head)  # pylint: disable=protected-access
    resolved: list[tuple[pathlib.Path, str]] = []

    def resolve_commit(path: pathlib.Path, revision: str) -> str:
        resolved.append((path, revision))
        return revision

    monkeypatch.setattr(mutation_targets, "resolve_commit", resolve_commit)
    with pytest.raises(SystemExit) as captured:
        atk.main(_edit_plan_args(tmp_path, filename, "統合本文", plan), home=tmp_path, now=_FIXED_DT)

    assert captured.value.code == 2
    assert "state: hold" in source.read_text(encoding="utf-8")
    assert not resolved
    assert not (notes / "processing" / filename).exists()


class TestStartProcessingFailureBoundaries:
    """一括移動後のcommit・push失敗と限定復旧の境界を検証する。"""

    def test_commit_failure_leaves_only_requested_moves_and_commit_recovers_once(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        """commit前失敗後は指定移動だけを`atk wi commit`で1回復旧できる。"""
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        _write_awi_file(notes, "fb-002.md")
        monkeypatch.setattr(_wi_sync, "repo_lock", lambda *_args, **_kwargs: contextlib.nullcontext())
        monkeypatch.setattr(_wi_sync, "push_pending_commits", lambda _path: None)
        monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
        transition_calls: list[str] = []

        def fail_commit(*_args: object, **_kwargs: object) -> None:
            transition_calls.append("transition")
            raise subprocess.CalledProcessError(1, ["git", "commit"])

        monkeypatch.setattr(_wi_sync, "commit_and_push", fail_commit)
        with pytest.raises(subprocess.CalledProcessError):
            mutation_transitions.transition_entries(
                notes,
                action="start-processing",
                filenames=["fb-001.md", "fb-002.md"],
                target_repo="github.com/example/foo",
                now=_FIXED_DT,
            )

        assert transition_calls == ["transition"]
        assert sorted(path.name for path in (notes / "2026/10").iterdir()) == ["fb-001.md", "fb-002.md"]
        assert all("state: processing" in path.read_text(encoding="utf-8") for path in (notes / "2026/10").iterdir())
        assert not (notes / "inbox").exists()

        status_outputs = [" M 2026/10/fb-001.md\n M 2026/10/fb-002.md\n", ""]
        recovery_calls: list[tuple[object, ...]] = []
        push_calls: list[pathlib.Path] = []

        def fake_status(cmd: list[str], *_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]:
                return subprocess.CompletedProcess(cmd, 0, "origin/main\n", "")
            assert cmd[:3] == ["git", "status", "--porcelain"]
            return subprocess.CompletedProcess(cmd, 0, status_outputs.pop(0), "")

        def recover_commit(*args: object, **_kwargs: object) -> None:
            recovery_calls.append(args)

        monkeypatch.setattr(subprocess, "run", fake_status)
        monkeypatch.setattr(_wi_sync, "commit_and_push", recover_commit)
        monkeypatch.setattr(_wi_sync, "push_pending_commits", push_calls.append)
        assert mutation_targets.commit_entries(notes).changed is True
        assert mutation_targets.commit_entries(notes).changed is False
        assert len(recovery_calls) == 1
        assert push_calls == [notes, notes, notes]

    def test_push_failure_after_transition_commit_is_not_success(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        """遷移commit後のpush失敗はcleanな未pushcommitを残し、完了扱いしない。"""
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        _write_awi_file(notes, "fb-002.md")
        for state in ("processing", "adopted", "rejected"):
            (notes / state).mkdir()
        _init_notes_with_origin(notes, tmp_path / "origin.git")
        monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
        before_head = git_repository.run_git(notes, "rev-parse", "HEAD").stdout.strip()
        calls: list[str] = []

        real_push = _wi_sync.push_pending_commits

        def fail_push(path: pathlib.Path) -> int | None:
            # 遷移前の同期のpushは実物のまま通し、遷移commitの後のpushだけを失敗させる。
            if git_repository.git_output(path, "rev-parse", "HEAD") == before_head:
                return real_push(path)
            calls.append("push")
            raise subprocess.CalledProcessError(1, ["git", "push"])

        monkeypatch.setattr(_wi_sync, "_push_claim", fail_push)
        with pytest.raises(subprocess.CalledProcessError) as exc_info:
            mutation_transitions.transition_entries(
                notes,
                action="start-processing",
                filenames=["fb-001.md", "fb-002.md"],
                target_repo="github.com/example/foo",
                now=_FIXED_DT,
            )

        assert exc_info.value.cmd == ["git", "push"]
        assert calls == ["push"]
        assert sorted(path.name for path in (notes / "2026/10").iterdir()) == ["fb-001.md", "fb-002.md"]
        assert all("state: processing" in path.read_text(encoding="utf-8") for path in (notes / "2026/10").iterdir())
        assert not (notes / "inbox").exists()
        after_head = git_repository.run_git(notes, "rev-parse", "HEAD").stdout.strip()
        assert after_head != before_head
        status = git_repository.run_git(notes, "status", "--porcelain")
        assert status.stdout == ""
        upstream_check = git_repository.run_git(notes, "merge-base", "--is-ancestor", after_head, "@{u}", check=False)
        assert upstream_check.returncode != 0


def test_git_head_rejects_non_oid_with_status_guidance(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, *_args, **_kwargs: subprocess.CompletedProcess(cmd, 0, "not-an-oid\n", ""),
    )

    with pytest.raises(_wi_web_input.WebInputError) as exc_info:
        mutation_targets._git_head(tmp_path)  # pylint: disable=protected-access

    assert f"git -C {tmp_path} status" in exc_info.value.next_action


@pytest.mark.parametrize(
    ("text", "expected_reason"),
    [
        ("本文だけ\n", "frontmatterを解析できない"),
        ("---\ntype: awi\n---\n\n本文\n", "target_repoが無い"),
    ],
)
def test_entry_target_repo_failure_guides_to_show_and_report(
    text: str,
    expected_reason: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "broken.md"

    with pytest.raises(SystemExit) as exc_info:
        mutation_targets.entry_target_repo(path, text)  # pylint: disable=protected-access

    assert exc_info.value.code == 2
    failure, next_action = capsys.readouterr().err.splitlines()
    assert expected_reason in failure
    assert next_action.startswith("次の操作: ")
    assert "`atk wi show broken.md`" in next_action


def test_transition_with_multiple_target_repos_mismatch_names_recovery(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "entry.md")
    _disable_transition_git(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        mutation_transitions.transition_entries(
            notes,
            action="start-processing",
            filenames=["entry.md"],
            now=_FIXED_DT,
            target_repo=["github.com/example/a", "github.com/example/b"],
        )

    assert exc_info.value.code == 2
    failure, next_action = capsys.readouterr().err.splitlines()
    assert "target_repoが一致しない" in failure
    assert next_action.startswith("次の操作: ")
    assert "--target-repo" in next_action
    assert "atk wi show entry.md" in next_action
    assert "state: inbox" in (notes / "2026/10/entry.md").read_text(encoding="utf-8")
