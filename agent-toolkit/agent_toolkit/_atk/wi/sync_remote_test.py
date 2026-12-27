import os
import pathlib
import subprocess
import time
import types

import pytest

from agent_toolkit._atk import config_shared_migration, git_sync
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import UPSTREAM
from agent_toolkit._testing.user_directories import replace_user_directories
from agent_toolkit._testing.wi_sync_support import _remote_sync as _remote_sync


@pytest.mark.usefixtures("remote_sync")
class TestCommitAndPushRetry:
    @pytest.fixture(autouse=True)
    def _isolate_lock_dir(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        replace_user_directories(monkeypatch, state=tmp_path / "state")

    def test_combines_divergent_commits_and_pushes_both_results(self, tmp_path: pathlib.Path) -> None:
        remote, local, _other = TestExplicitUpstreamIntegration()._make_remote_and_clones(tmp_path)
        (local / "local.md").write_text("ローカル成果\n", encoding="utf-8")
        with _wi_sync.repo_lock(local):
            _wi_sync.commit_and_push(local, "local result", ["local.md"])
        head = git_repository.git_output(local, "rev-parse", "HEAD")
        assert git_repository.git_output(remote, "rev-parse", "main") == head
        assert git_repository.git_output(local, "rev-parse", "@{u}") == head
        assert git_repository.git_output(remote, "show", "main:local.md") == "ローカル成果"
        assert git_repository.git_output(remote, "show", "main:queue.md") == "updated"
        assert git_repository.git_output(local, "status", "--porcelain") == ""

    def test_reraises_when_push_keeps_failing(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        waited: list[float] = []
        monkeypatch.setattr(git_sync, "time", types.SimpleNamespace(time=time.time, sleep=waited.append))
        remote, local, _other = TestExplicitUpstreamIntegration()._make_remote_and_clones(tmp_path)
        hook = remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho >> attempts\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        before_remote = git_repository.git_output(remote, "rev-parse", "main")
        (local / "local.md").write_text("ローカル成果\n", encoding="utf-8")
        with pytest.raises(subprocess.CalledProcessError, match="push") as caught, _wi_sync.repo_lock(local):
            _wi_sync.commit_and_push(local, "local result", ["local.md"])
        assert "(fetch first)" in caught.value.stderr
        assert waited == [4.0, 8.0]
        assert len((remote / "attempts").read_text(encoding="utf-8").splitlines()) == 3
        assert git_repository.git_output(remote, "rev-parse", "main") == before_remote
        assert git_repository.git_output(local, "show", "HEAD:local.md") == "ローカル成果"

    def test_overlapping_file_keeps_both_versions_and_fails_the_operation(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        remote, local, _other = TestExplicitUpstreamIntegration()._make_remote_and_clones(tmp_path)
        (local / "queue.md").write_text("ローカル競合\n", encoding="utf-8")
        with pytest.raises(ActionableError, match="queue.md") as caught, _wi_sync.repo_lock(local):
            _wi_sync.commit_and_push(local, "local conflict", ["queue.md"])
        assert "`conflicts/<ID>/`" in caught.value.next_action
        assert "queue.md（写し: conflicts/" in capsys.readouterr().err
        assert git_repository.git_output(local, "rev-parse", "HEAD") == git_repository.git_output(remote, "rev-parse", "main")
        assert git_repository.git_output(remote, "show", "main:queue.md") == "updated"
        (copy,) = (local / "conflicts").glob("*/queue.md")
        assert copy.read_text(encoding="utf-8") == "ローカル競合\n"
        assert not git_repository.git_output(local, "status", "--porcelain")


class TestExplicitUpstreamIntegration:
    def _make_remote_and_clones(
        self,
        tmp_path: pathlib.Path,
    ) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
        remote = tmp_path / "remote.git"
        seed = tmp_path / "seed"
        old_copy = tmp_path / "old-copy"
        new_copy = tmp_path / "new-copy"
        git_repository.init_bare_repository(remote)
        git_repository.init_repository(seed, initial_branch="main")
        (seed / "queue.md").write_text("initial\n", encoding="utf-8")
        git_repository.run_git(seed, "add", "queue.md")
        git_repository.run_git(seed, "commit", "-m", "initial")
        git_repository.run_git(seed, "remote", "add", "origin", str(remote))
        git_repository.run_git(seed, "push", "-u", "origin", "main")
        git_repository.run_git(seed, "switch", "-c", "side")
        (seed / "side.md").write_text("side\n", encoding="utf-8")
        git_repository.run_git(seed, "add", "side.md")
        git_repository.run_git(seed, "commit", "-m", "side")
        git_repository.run_git(seed, "push", "-u", "origin", "side")
        git_repository.run_git(seed, "switch", "main")
        git_repository.run_git(tmp_path, "clone", str(remote), str(old_copy))
        git_repository.run_git(tmp_path, "clone", str(remote), str(new_copy))
        (seed / "queue.md").write_text("updated\n", encoding="utf-8")
        git_repository.run_git(seed, "add", "queue.md")
        git_repository.run_git(seed, "commit", "-m", "update")
        git_repository.run_git(seed, "push")
        return remote, old_copy, new_copy

    def test_explicit_upstream_succeeds_when_fetch_head_has_multiple_candidates(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _remote, old_copy, new_copy = self._make_remote_and_clones(tmp_path)

        old_result = git_repository.run_git(
            old_copy,
            "-c",
            "pull.rebase=true",
            "pull",
            "origin",
            "main",
            "side",
            check=False,
        )
        assert old_result.returncode != 0
        assert "multiple branches" in old_result.stderr

        original_run_git = _wi_sync.run_git  # noqa: SLF001

        def run_with_competing_fetch(args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None:
            original_run_git(args, cwd, forward_error_output=forward_error_output)
            if args == ["fetch"]:
                git_repository.run_git(cwd, "fetch", "origin", "main", "side")

        monkeypatch.setattr(_wi_sync, "run_git", run_with_competing_fetch)
        with _wi_sync.repo_lock(new_copy):  # noqa: SLF001
            _wi_sync.pull(new_copy)  # noqa: SLF001

        assert (
            git_repository.run_git(new_copy, "rev-parse", "HEAD").stdout
            == git_repository.run_git(new_copy, "rev-parse", "@{u}").stdout
        )

    def test_sync_is_local_when_upstream_is_unset(self, tmp_path: pathlib.Path) -> None:
        _remote, old_copy, _new_copy = self._make_remote_and_clones(tmp_path)
        git_repository.run_git(old_copy, "branch", "--unset-upstream")
        original = git_repository.git_output(old_copy, "rev-parse", "HEAD")
        with _wi_sync.repo_lock(old_copy):
            _wi_sync.pull(old_copy)  # noqa: SLF001
        assert git_repository.git_output(old_copy, "rev-parse", "HEAD") == original

    @pytest.mark.parametrize("failed", [True, False])
    def test_fetch_without_integration_keeps_notice(self, tmp_path, capsys, failed):
        remote, local, _peer = self._make_remote_and_clones(tmp_path)
        if failed:
            git_repository.run_git(local, "remote", "set-url", "origin", str(tmp_path / "absent"))
        result = git_repository.run_git(local, "fetch", check=False)
        assert (result.returncode != 0) is failed
        assert not _wi_sync.pulled_recently(local)
        background_sync.prepare_read(local, skip=True, force=False)
        assert "未同期の内容" in capsys.readouterr().err
        if failed:
            git_repository.run_git(local, "remote", "set-url", "origin", str(remote))
        background_sync.prepare_read(local, skip=False, force=True)
        assert (local / "queue.md").read_text(encoding="utf-8") == "updated\n"
        assert _wi_sync.pulled_recently(local)
        background_sync.prepare_read(local, skip=True, force=False)
        assert "未同期の内容" not in capsys.readouterr().err

    def test_shared_config_pull_refreshes_wi(self, tmp_path, capsys):
        _, local, _ = self._make_remote_and_clones(tmp_path)
        with _wi_sync.repo_lock(local):
            assert config_shared_migration._sync(local, local / "config.json")
        assert (local / "queue.md").read_text(encoding="utf-8") == "updated\n"
        assert _wi_sync.pulled_recently(local)
        background_sync.prepare_read(local, skip=True, force=False)
        assert "未同期の内容" not in capsys.readouterr().err

    def test_recent_predicate_requires_upstream_ancestor_in_addition_to_time(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _remote, behind, ahead = self._make_remote_and_clones(tmp_path)
        git_repository.run_git(behind, "fetch")
        git_repository.run_git(ahead, "config", "user.email", "test@example.com")
        git_repository.run_git(ahead, "config", "user.name", "test")
        (ahead / "local.md").write_text("local\n", encoding="utf-8")
        git_repository.run_git(ahead, "add", "local.md")
        git_repository.run_git(ahead, "commit", "-m", "local")

        for repo in (behind, ahead):
            _wi_sync.record_pull(repo)
            os.utime(_wi_sync.sync_path(repo).with_suffix(".received"), (1000.0, 1000.0))
        monkeypatch.setattr(_wi_sync.time, "time", lambda: 1010.0)

        assert _wi_sync.pulled_recently(behind) is False  # noqa: SLF001
        assert _wi_sync.pulled_recently(ahead) is True  # noqa: SLF001

    @pytest.mark.parametrize("kind", ["local-only", "untracked"])
    def test_recent_predicate_excludes_repository_without_upstream(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        kind: str,
    ) -> None:
        repo = tmp_path / kind
        git_repository.init_repository(repo, initial_branch="main", files={"entry.md": "entry\n"}, commit_message="initial")
        fetch_head = repo / ".git" / "FETCH_HEAD"
        fetch_head.touch()
        os.utime(fetch_head, (1000.0, 1000.0))
        monkeypatch.setattr(_wi_sync.time, "time", lambda: 1010.0)

        assert _wi_sync.pulled_recently(repo) is False  # noqa: SLF001


class TestSharing:
    def test_legacy_marker_does_not_override_upstream(self, tmp_path: pathlib.Path) -> None:
        notes, remote = tmp_path / "notes", tmp_path / "remote.git"
        git_repository.init_repository(notes, initial_branch="main", files={"entry.md": "本文\n"}, commit_message="initial")
        marker = notes / ".agent-toolkit-local-only"
        marker.touch()
        assert git_sync.sharing(notes) is None
        git_repository.init_bare_repository(remote)
        git_repository.run_git(notes, "remote", "add", "origin", str(remote))
        git_repository.run_git(notes, "push", "-u", "origin", "main")
        assert git_sync.sharing(notes) == UPSTREAM and marker.exists()


class TestPullAndCommitPushSkipWithoutRemote:
    def test_pull_is_noop_without_remote(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []
        monkeypatch.setattr(_wi_sync, "run_git", lambda args, cwd, **_kwargs: calls.append(args))  # noqa: ARG005
        with _wi_sync.repo_lock(tmp_path):  # noqa: SLF001
            _wi_sync.pull(tmp_path)  # noqa: SLF001
        assert not any(call[0] in ("fetch", "merge") for call in calls)

    def test_commit_and_push_skips_push_without_remote(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []
        monkeypatch.setattr(_wi_sync, "run_git", lambda args, cwd, **_kwargs: calls.append(args))  # noqa: ARG005
        with _wi_sync.repo_lock(tmp_path):  # noqa: SLF001
            _wi_sync.commit_and_push(tmp_path, "chore: test", ["inbox"])  # noqa: SLF001
        assert calls == [["add", "--all", "--", "inbox"], ["commit", "-m", "chore: test", "--", "inbox"]]


_FETCH_MERGE = [["fetch"], ["merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "@{u}"]]


def _remote_calls(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if call[0] in ("fetch", "merge", "rebase", "push")]


@pytest.mark.usefixtures("remote_sync")
class TestPullIfStale:
    @staticmethod
    def _record_git(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, fetched_at: float | None, now: float
    ) -> list[list[str]]:
        if fetched_at is not None:
            monkeypatch.setattr(_wi_sync, "last_pull_time", lambda _notes: fetched_at)
        monkeypatch.setattr(_wi_sync.time, "time", lambda: now)
        calls: list[list[str]] = []
        monkeypatch.setattr(_wi_sync, "run_git", lambda args, cwd, **_kwargs: calls.append(args))  # noqa: ARG005
        return calls

    @pytest.mark.parametrize(
        ("fetched_at", "now", "pulled"),
        [(1000.0, 1010.0, False), (1000.0, 1100.0, True), (None, 1010.0, True)],
        ids=["recent", "due", "fetch-head-missing"],
    )
    def test_pulls_only_when_stale(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, fetched_at: float | None, now: float, pulled: bool
    ) -> None:
        calls = self._record_git(tmp_path, monkeypatch, fetched_at, now)
        with _wi_sync.repo_lock(tmp_path):  # noqa: SLF001
            assert _wi_sync.pull_if_stale(tmp_path) is pulled
        assert _remote_calls(calls) == (_FETCH_MERGE if pulled else [])

    def test_public_pull_ignores_rate_limit(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._record_git(tmp_path, monkeypatch, 1000.0, 1010.0)
        with _wi_sync.repo_lock(tmp_path):  # noqa: SLF001
            _wi_sync.pull(tmp_path)
        assert _remote_calls(calls) == _FETCH_MERGE


@pytest.mark.usefixtures("remote_sync")
class TestPullWithRecentNotice:
    @pytest.mark.parametrize("mode", ["recent", "forced", "expired"])
    def test_recent_and_forced_reads_preserve_or_refresh_saved_entries(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        mode: str,
    ) -> None:
        remote, local, peer = TestExplicitUpstreamIntegration()._make_remote_and_clones(tmp_path)
        with _wi_sync.repo_lock(local):
            _wi_sync.pull(local)
        before = git_repository.git_output(local, "rev-parse", "HEAD")
        fetch_mtime = _wi_sync.last_pull_time(local)
        assert fetch_mtime is not None
        git_repository.run_git(peer, "pull", "--ff-only")
        (peer / "new.md").write_text("新しい本文\n", encoding="utf-8")
        latest = git_repository.commit_all(peer, "new remote body")
        git_repository.run_git(peer, "push")
        monkeypatch.setattr(_wi_sync.time, "time", lambda: fetch_mtime + (30.0 if mode == "expired" else 10.0))
        with _wi_sync.repo_lock(local):
            _wi_sync.pull_with_recent_reuse(local, force_pull=mode == "forced")
        expected = before if mode == "recent" else latest
        assert git_repository.git_output(local, "rev-parse", "HEAD") == expected
        assert git_repository.git_output(remote, "rev-parse", "main") == latest
        assert (local / "queue.md").read_text(encoding="utf-8") == "updated\n"
        assert git_repository.git_output(local, "status", "--porcelain") == ""
        if mode == "recent":
            assert not (local / "new.md").exists()
        else:
            assert (local / "new.md").read_text(encoding="utf-8") == "新しい本文\n"

    @pytest.mark.parametrize("failing", _FETCH_MERGE, ids=["fetch", "merge"])
    def test_git_failure_stops_before_later_steps(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        failing: list[str],
    ) -> None:
        calls: list[list[str]] = []

        def run_git(args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None:
            del forward_error_output, cwd
            calls.append(args)
            if args == failing:
                raise subprocess.CalledProcessError(1, ["git", *args])

        monkeypatch.setattr(_wi_sync, "run_git", run_git)
        with (
            pytest.raises(subprocess.CalledProcessError),
            _wi_sync.repo_lock(tmp_path),  # noqa: SLF001
        ):
            _wi_sync.pull_with_recent_reuse(tmp_path, force_pull=True)  # noqa: SLF001

        assert _remote_calls(calls)[-1] == failing

    def test_failed_merge_after_recent_fetch_is_retried(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        integration = TestExplicitUpstreamIntegration()
        _remote, local, _other = integration._make_remote_and_clones(tmp_path)
        git_repository.run_git(local, "config", "user.email", "test@example.com")
        git_repository.run_git(local, "config", "user.name", "test")
        (local / "local.md").write_text("local\n", encoding="utf-8")
        git_repository.run_git(local, "add", "local.md")
        git_repository.run_git(local, "commit", "-m", "local")
        git_repository.run_git(local, "fetch")
        merge_result = git_repository.run_git(
            local, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "@{u}", check=False
        )
        assert merge_result.returncode != 0
        fetch_head = local / ".git" / "FETCH_HEAD"
        fetch_mtime = fetch_head.stat().st_mtime
        monkeypatch.setattr(_wi_sync.time, "time", lambda: fetch_mtime + 1.0)

        with _wi_sync.repo_lock(local):  # noqa: SLF001
            _wi_sync.pull_with_recent_reuse(local)  # noqa: SLF001

        assert git_repository.run_git(local, "merge-base", "--is-ancestor", "@{u}", "HEAD", check=False).returncode == 0
        assert (local / "local.md").read_text(encoding="utf-8") == "local\n"
        assert (local / "queue.md").read_text(encoding="utf-8") == "updated\n"
        assert git_repository.git_output(local, "status", "--porcelain") == ""
