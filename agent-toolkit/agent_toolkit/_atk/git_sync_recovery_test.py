import concurrent.futures
import datetime
import os
import pathlib
import re
import shlex
import subprocess
import threading

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk.detached_commit import Upstream
from agent_toolkit._atk.wi import background_sync, frontmatter
from agent_toolkit._atk.wi import mutations as _atk_wi_mutations
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.layout import entry_path, entry_state_of
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import (  # noqa: F401
    REAL_GIT_CPU,
    _agent_output_fixture,
    _remote_sync_fixture,
)

_HISTORY_REJECTION = " ! [rejected] main -> main (fetch first)\n"


def _init_diverged_mq_repos(
    tmp_path: pathlib.Path, *, filename: str = "20260831-101752-001.md"
) -> tuple[pathlib.Path, pathlib.Path]:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    local = tmp_path / "local"
    peer = tmp_path / "peer"
    origin.mkdir()
    git_repository.init_bare_repository(origin)
    seed.mkdir()
    git_repository.init_repository(seed, initial_branch="main")
    git_repository.run_git(seed, "config", "user.name", "sync-test")
    git_repository.run_git(seed, "config", "user.email", "sync-test@example.invalid")
    source = entry_path(seed, filename, fallback_date=datetime.date(2026, 8, 31))
    source.parent.mkdir(parents=True)
    source.write_text("---\ntype: awi\nstate: processing\n---\n\n同じ項目\n", encoding="utf-8")
    git_repository.run_git(seed, "add", ".")
    git_repository.run_git(seed, "commit", "-m", "base")
    git_repository.run_git(seed, "remote", "add", "origin", str(origin))
    git_repository.run_git(seed, "push", "-u", "origin", "main")
    for clone in (local, peer):
        git_repository.run_git(tmp_path, "clone", "--branch", "main", str(origin), str(clone))
        git_repository.run_git(clone, "config", "user.name", "sync-test")
        git_repository.run_git(clone, "config", "user.email", "sync-test@example.invalid")
    return local, peer


def _finish_entry(
    repo: pathlib.Path, timestamp: str, *, note: str | None = None, filename: str = "20260831-101752-001.md"
) -> None:
    source = entry_path(repo, filename)
    parsed = frontmatter.parse_frontmatter(source.read_text(encoding="utf-8"))
    assert parsed is not None
    metadata, body = parsed
    metadata["state"] = "adopted"
    body += f"\n## 処理結果\n\n- 採否: adopted\n- 処理日時: {timestamp}\n"
    if note is not None:
        body += f"- メモ: {note}\n"
    source.write_text(frontmatter.serialize_frontmatter(metadata, body), encoding="utf-8")
    git_repository.run_git(repo, "add", "--all")
    git_repository.run_git(repo, "commit", "-m", "chore: process 1 entry (adopted)")


def _create_matching_tree_divergence(local: pathlib.Path, peer: pathlib.Path) -> str:
    for repo, message in ((local, "local equivalent"), (peer, "peer equivalent")):
        (repo / "equivalent.txt").write_text("same\n", encoding="utf-8")
        git_repository.run_git(repo, "add", "equivalent.txt")
        git_repository.run_git(repo, "commit", "-m", message)
    git_repository.run_git(peer, "push")
    return git_repository.run_git(peer, "rev-parse", "HEAD").stdout.strip()


@REAL_GIT_CPU
def test_wi_hold_defers_dirty_divergence_and_commit_recovers(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    local, peer = _init_diverged_mq_repos(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(local))
    monkeypatch.chdir(tmp_path)
    original_run = _wi_sync.run_git
    injected = False
    dirty = local / "plans" / "memo.md"
    dirty.parent.mkdir()
    (local / "__pycache__").mkdir()
    (local / "__pycache__" / "a.pyc").write_bytes(b"cache")

    def run_git(args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True, **_kwargs: object) -> None:
        nonlocal injected
        if args[0] == "commit" and not injected:
            injected = True
            (peer / "plans").mkdir()
            (peer / "plans" / "memo.md").write_text("他のクローンの変更\n", encoding="utf-8")
            git_repository.run_git(peer, "add", "plans/memo.md")
            git_repository.run_git(peer, "commit", "-m", "peer update")
            git_repository.run_git(peer, "push")
            dirty.write_text("書きかけ\n", encoding="utf-8")
        original_run(args, cwd, forward_error_output=forward_error_output)

    monkeypatch.setattr(_wi_sync, "run_git", run_git)
    monkeypatch.setattr(background_sync, "schedule", lambda _notes: None)
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "hold", "20260831-101752-001.md"], home=tmp_path)
    held = capsys.readouterr()
    assert held.out.splitlines()[0].startswith("成功: ")
    assert "失敗: " not in held.err
    assert background_sync.run(local) is False
    assert background_sync.read_status(local)["state"] == "recovery-required"
    assert entry_state_of(entry_path(local, "20260831-101752-001.md")) == "hold"

    with pytest.raises(SystemExit, match="1"):
        atk.main(["wi", "commit"], home=tmp_path)
    assert "plans/memo.md" in capsys.readouterr().err
    assert dirty.read_text(encoding="utf-8") == "他のクローンの変更\n"
    (copy,) = (local / "conflicts").glob("*/plans/memo.md")
    assert copy.read_text(encoding="utf-8") == "書きかけ\n"
    assert git_repository.git_output(local, "status", "--porcelain") == "?? __pycache__/"
    assert git_repository.run_git(local, "rev-list", "--left-right", "--count", "HEAD...@{u}").stdout.split() == ["0", "0"]


@pytest.mark.usefixtures("remote_sync")
def test_push_suppresses_output_of_recovered_first_push(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    calls: list[tuple[list[str], bool]] = []

    def run_git(args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None:
        del cwd
        calls.append((args, forward_error_output))
        if args == ["push"] and len([call for call, _forward in calls if call == ["push"]]) == 1:
            raise subprocess.CalledProcessError(
                1,
                ["git", *args],
                output="rejected stdout\n",
                stderr=_HISTORY_REJECTION,
            )
        if args == ["merge-base", "--is-ancestor", "@{u}", "HEAD"]:
            raise subprocess.CalledProcessError(1, ["git", *args])

    with _atk_git_sync.repo_lock(repo):
        _atk_git_sync.push_pending_commits(repo, run_git=run_git)

    assert calls[0] == (["push"], False)
    assert calls[-2:] == [(["merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "@{u}"], False), (["push"], False)]
    assert capsys.readouterr().err == ""


@pytest.mark.usefixtures("remote_sync")
def test_push_reports_output_of_unresolved_first_push(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    original_error = subprocess.CalledProcessError(
        1,
        ["git", "push"],
        output="rejected stdout\n",
        stderr="rejected stderr\n",
    )

    def run_git(args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None:
        del cwd, forward_error_output
        if args == ["push"]:
            raise original_error
        raise subprocess.CalledProcessError(1, ["git", *args])

    with _atk_git_sync.repo_lock(repo), pytest.raises(subprocess.CalledProcessError) as exc_info:
        _atk_git_sync.push_pending_commits(repo, run_git=run_git)

    assert exc_info.value is original_error
    stderr = capsys.readouterr().err
    assert "rejected stdout\nrejected stderr\n" in stderr
    assert "private-notesのプッシュに失敗した" in stderr


@pytest.mark.usefixtures("remote_sync")
@pytest.mark.parametrize("remote_accepted", [False, True], ids=["before-acceptance", "response-lost"])
@REAL_GIT_CPU
def test_next_sync_keeps_one_update_after_failed_push(tmp_path: pathlib.Path, remote_accepted: bool) -> None:
    local, _peer = _init_diverged_mq_repos(tmp_path)
    origin = tmp_path / "origin.git"
    base = git_repository.git_output(origin, "rev-parse", "refs/heads/main")
    _finish_entry(local, "2026-08-31T04:00:00Z", note="採用")
    update = git_repository.git_output(local, "rev-parse", "HEAD")
    fault = subprocess.CalledProcessError(1, ["git", "push"], stderr="connection closed")

    def push_without_response(args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None:
        if args != ["push"] or remote_accepted:
            _atk_git_sync._run_git(args, cwd, forward_error_output=forward_error_output)
        if args == ["push"]:
            raise fault

    with _atk_git_sync.repo_lock(local):
        if remote_accepted:
            assert _atk_git_sync.push_pending_commits(local, run_git=push_without_response) == 1
        else:
            with pytest.raises(subprocess.CalledProcessError) as failed:
                _atk_git_sync.push_pending_commits(local, run_git=push_without_response)
            assert failed.value is fault

    assert git_repository.git_output(origin, "rev-parse", "refs/heads/main") == (update if remote_accepted else base)
    assert git_repository.git_output(local, "rev-parse", "HEAD") == update
    assert not git_repository.git_output(local, "status", "--porcelain")

    with _atk_git_sync.repo_lock(local):
        assert _atk_git_sync.push_pending_commits(local) == (0 if remote_accepted else 1)

    assert git_repository.git_output(origin, "rev-list", f"{base}..refs/heads/main").splitlines() == [update]
    assert git_repository.git_output(local, "rev-parse", "HEAD") == update
    assert not git_repository.git_output(local, "status", "--porcelain")


@pytest.mark.parametrize("operation", ["pull", "push"])
@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.parametrize("agent_environment", [False, True])
@REAL_GIT_CPU
def test_sync_recovers_matching_tree_divergence(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    dirty: bool,
    monkeypatch: pytest.MonkeyPatch,
    agent_environment: bool,
) -> None:
    if agent_environment:
        monkeypatch.setenv("AI_AGENT", "1")
    local, peer = _init_diverged_mq_repos(tmp_path)
    upstream = _create_matching_tree_divergence(local, peer)
    if dirty:
        source = entry_path(local, "20260831-101752-001.md")
        source.write_text(source.read_text(encoding="utf-8") + "\nstaged\n", encoding="utf-8")
        git_repository.run_git(local, "add", str(source.relative_to(local)))
        (local / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    status_before = git_repository.run_git(local, "status", "--porcelain").stdout

    with _atk_git_sync.repo_lock(local):
        if operation == "pull":
            _wi_sync.pull(local)
        else:
            _atk_git_sync.push_pending_commits(local)

    assert git_repository.run_git(local, "rev-parse", "HEAD").stdout.strip() == upstream
    assert git_repository.run_git(local, "status", "--porcelain").stdout == status_before
    assert not capsys.readouterr().err


@pytest.mark.parametrize("operation", ["pull", "push"])
@pytest.mark.parametrize("agent_environment", [False, True])
@pytest.mark.parametrize(
    "filename",
    [
        "20260831-101752-001.md",
        "日本語 space.md",
        pytest.param(
            "日本語 space\n改行.md",
            marks=pytest.mark.skipif(os.name == "nt", reason="Windowsのファイル名は改行を許可しない"),
        ),
    ],
)
@REAL_GIT_CPU
def test_mq_sync_recovers_duplicate_terminal_commit(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    agent_environment: bool,
    filename: str,
) -> None:
    if agent_environment:
        monkeypatch.setenv("AI_AGENT", "1")
    local, peer = _init_diverged_mq_repos(tmp_path, filename=filename)
    _finish_entry(local, "2026-08-31T20:42:20+00:00", filename=filename)
    _finish_entry(peer, "2026-08-31T20:48:40+00:00", filename=filename)
    git_repository.run_git(peer, "push")
    upstream = git_repository.run_git(peer, "rev-parse", "HEAD").stdout.strip()

    if operation == "pull":
        with _atk_git_sync.repo_lock(local):
            _wi_sync.pull(local)
    else:
        assert _atk_wi_mutations.commit_entries(local).changed is False

    assert git_repository.run_git(local, "rev-parse", "HEAD").stdout.strip() == upstream
    assert git_repository.run_git(local, "status", "--porcelain").stdout == ""
    assert not capsys.readouterr().err


@REAL_GIT_CPU
def test_mq_pull_combines_clean_divergence(
    tmp_path: pathlib.Path,
) -> None:
    local, peer = _init_diverged_mq_repos(tmp_path)
    (local / "local.txt").write_text("local\n", encoding="utf-8")
    git_repository.run_git(local, "add", "local.txt")
    git_repository.run_git(local, "commit", "-m", "local change")
    (peer / "remote.txt").write_text("remote\n", encoding="utf-8")
    git_repository.run_git(peer, "add", "remote.txt")
    git_repository.run_git(peer, "commit", "-m", "remote change")
    git_repository.run_git(peer, "push")
    upstream = git_repository.run_git(peer, "rev-parse", "HEAD").stdout.strip()

    with _atk_git_sync.repo_lock(local):
        _wi_sync.pull(local)

    assert git_repository.run_git(local, "merge-base", "--is-ancestor", upstream, "HEAD").returncode == 0
    assert git_repository.run_git(local, "log", "-1", "--format=%s").stdout.strip() == "local change"
    assert git_repository.run_git(local, "status", "--porcelain").stdout == ""


@pytest.mark.parametrize("diverged", [False, True])
@pytest.mark.parametrize(
    ("exclude", "relative"),
    [
        ("*.log", "attachments/wi/report.log"),
        ("attachments/", "attachments/wi/report.log"),
        ("attachments/", "attachments/wi"),
        ("attachments/", "attachments/wi/report.log/local.txt"),
    ],
)
@REAL_GIT_CPU
def test_pull_preserves_ignored_files(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], diverged: bool, exclude: str, relative: str
) -> None:
    local, peer = _init_diverged_mq_repos(tmp_path)
    if diverged:
        (local / "local.txt").write_bytes(b"local")
        git_repository.commit_all(local, "local")
    before = git_repository.git_output(local, "rev-parse", "HEAD")
    incoming = "attachments/wi/report.log"
    (peer / incoming).parent.mkdir(parents=True)
    (peer / incoming).write_bytes(b"remote")
    git_repository.commit_all(peer, "attach")
    git_repository.run_git(peer, "push")
    (local / ".git/info/exclude").write_text(exclude + "\n", encoding="utf-8")
    blocked = local / relative
    blocked.parent.mkdir(parents=True)
    blocked.write_bytes(b"draft")
    cache = local / "attachments/cache.log"
    cache.write_bytes(b"cache")

    with _atk_git_sync.repo_lock(local), pytest.raises(_atk_git_sync.UnsavedChangesError):
        _wi_sync.pull(local)
    assert blocked.read_bytes() == b"draft"
    assert git_repository.git_output(local, "rev-parse", "HEAD") == before
    message = capsys.readouterr().err
    assert message.count(relative) == 1 and cache.name not in message
    assert "無視対象" in message and "外へ移" in message and "atk wi commit" not in message

    blocked.rename(tmp_path / "saved")
    with _atk_git_sync.repo_lock(local):
        _wi_sync.pull(local)
    assert (local / incoming).read_bytes() == b"remote"
    assert cache.read_bytes() == b"cache"


@REAL_GIT_CPU
@pytest.mark.parametrize("operation", ["pull", "pull-pending", "periodic"])
def test_sync_preserves_a_later_background_conflict(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    local, peer = _init_diverged_mq_repos(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(local))
    if operation == "pull-pending":
        (local / "local").write_bytes(b"local")
        git_repository.commit_all(local, "local")
    attachment = pathlib.Path("attachments/20260831-101752-001/report.log")
    (local / ".git/info/exclude").write_text("attachments/\n", encoding="utf-8")
    for repo, content in ((local, b"draft"), (peer, b"remote")):
        (repo / attachment).parent.mkdir(parents=True)
        (repo / attachment).write_bytes(content)
    git_repository.commit_all(peer, "attach")
    pulled = threading.Event()

    def sync_after_pull() -> dict:
        assert pulled.wait(timeout=30)
        git_repository.run_git(peer, "push")
        assert background_sync.run(local) is False
        status = background_sync.read_status(local)
        assert status["state"] == "recovery-required"
        return status

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(sync_after_pull)

        def wait_for_conflict() -> None:
            pulled.set()
            worker.result(timeout=30)

        if operation == "periodic":
            differs = background_sync._differs_from_remote

            def delay_result(notes: pathlib.Path, target: Upstream) -> bool:
                changed = differs(notes, target)
                assert not changed
                wait_for_conflict()
                return changed

            monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV)
            monkeypatch.setattr(background_sync, "_differs_from_remote", delay_result)
            assert background_sync.follow_upstream(local, threading.Event()) is False
            background_sync.warn_if_unhealthy(local)
        else:
            warn = background_sync.warn_if_unhealthy

            def warn_after_worker(notes: pathlib.Path, **kwargs: Exception | None) -> bool:
                wait_for_conflict()
                return warn(notes, **kwargs)

            monkeypatch.setattr(background_sync, "warn_if_unhealthy", warn_after_worker)
            with pytest.raises(SystemExit, match="0"):
                atk.main(["wi", "pull"], home=tmp_path)
    assert background_sync.read_status(local) == worker.result()
    message = capsys.readouterr().err
    assert "取り込みは完了した" not in message
    assert attachment.as_posix() in message and "外へ移" in message
    assert (local / attachment).read_bytes() == b"draft"


@REAL_GIT_CPU
def test_cli_reports_one_recovery_then_only_pending_push(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    local, peer = _init_diverged_mq_repos(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(local))
    (local / "local").write_bytes(b"local")
    git_repository.commit_all(local, "local")
    (peer / "report.log").write_bytes(b"remote")
    git_repository.commit_all(peer, "attach")
    git_repository.run_git(peer, "push")
    (local / ".git/info/exclude").write_text("*.log\n", encoding="utf-8")
    draft = local / "report.log"
    draft.write_bytes(b"draft")

    assert background_sync.run(local) is False
    assert background_sync.warn_if_unhealthy(local)
    warning = capsys.readouterr().err
    assert "report.log" in warning and "無視対象" in warning and "外へ移" in warning
    for command in (["list", "--pull"], ["pull"], ["commit"]):
        with pytest.raises(SystemExit, match="1"):
            atk.main(["wi", *command], home=tmp_path)
        message = capsys.readouterr().err
        assert message.count("report.log") == message.count("次の操作: ") == message.count("失敗: ") == 1
        assert "ローカルのみ1件" in message
        if command == ["commit"]:
            assert "保留" in message
    assert draft.read_bytes() == b"draft"
    draft.rename(tmp_path / "saved")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "pull"], home=tmp_path)
    recovered = capsys.readouterr().err
    assert "未送信" in recovered and "report.log" not in recovered
    assert not background_sync.warn_if_unhealthy(local)
    assert draft.read_bytes() == b"remote"


@pytest.mark.parametrize("operation", ["pull", "push"])
@pytest.mark.parametrize("diverged", [False, True])
@REAL_GIT_CPU
def test_sync_preserves_unrelated_index_and_worktree(tmp_path: pathlib.Path, operation: str, diverged: bool) -> None:
    local, peer = _init_diverged_mq_repos(tmp_path)
    if diverged:
        (local / "local.txt").write_bytes(b"local")
        git_repository.commit_all(local, "local")
    (peer / "remote.txt").write_bytes(b"remote")
    git_repository.commit_all(peer, "remote")
    git_repository.run_git(peer, "push")
    entry = entry_path(local, "20260831-101752-001.md")
    relative = entry.relative_to(local).as_posix()
    original = entry.read_bytes()
    entry.write_bytes(b"staged")
    git_repository.run_git(local, "add", relative)
    entry.write_bytes(original)

    with _atk_git_sync.repo_lock(local):
        if operation == "pull":
            _wi_sync.pull(local)
        else:
            _atk_git_sync.push_pending_commits(local)
    assert git_repository.git_output(local, "show", f":{relative}") == "staged"
    assert entry.read_bytes() == original
    assert git_repository.git_output(local, "show", "HEAD:remote.txt") == "remote"
    if diverged:
        assert git_repository.git_output(local, "show", "HEAD:local.txt") == "local"
    if operation == "push":
        assert git_repository.git_output(local, "rev-parse", "HEAD") == git_repository.git_output(
            tmp_path / "origin.git", "rev-parse", "main"
        )


@REAL_GIT_CPU
def test_mq_pull_reports_dirty_divergence_without_rewriting(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes_root = tmp_path / "notes with spaces"
    notes_root.mkdir()
    local, peer = _init_diverged_mq_repos(notes_root)
    (local / "local.txt").write_text("local\n", encoding="utf-8")
    git_repository.run_git(local, "add", "local.txt")
    git_repository.run_git(local, "commit", "-m", "local change")
    local_head = git_repository.run_git(local, "rev-parse", "HEAD").stdout.strip()
    (peer / "remote.txt").write_text("remote\n", encoding="utf-8")
    git_repository.run_git(peer, "add", "remote.txt")
    git_repository.run_git(peer, "commit", "-m", "remote change")
    git_repository.run_git(peer, "push")
    (local / "remote.txt").write_text("dirty\n", encoding="utf-8")

    with _atk_git_sync.repo_lock(local), pytest.raises(subprocess.CalledProcessError):
        _wi_sync.pull(local)

    assert git_repository.run_git(local, "rev-parse", "HEAD").stdout.strip() == local_head
    assert not _atk_git_sync.is_rebase_in_progress(local)
    stderr = capsys.readouterr().err
    assert "未保存の変更がある" in stderr and "ローカルのみ1件、upstreamのみ1件" in stderr
    assert "- remote.txt" in stderr and "local.txt" not in stderr
    commands = [shlex.split(text) for text in re.findall(r"`(git -C [^`]+)`", stderr)]
    assert commands and all(argv[:3] == ["git", "-C", str(local)] for argv in commands)
    assert [argv[-1] for argv in commands] == ["status"]
    assert "remote.txt" in git_repository.git_output(peer, *commands[0][1:])
    assert stderr.count("失敗: ") == 1
    assert "private-notesのプルに失敗した" not in stderr
    lines = stderr.splitlines()
    failure_end = next(index for index, line in enumerate(lines) if line.startswith("次の操作: "))
    assert "`atk wi commit`" in lines[failure_end] and "rebase" not in lines[failure_end]


@REAL_GIT_CPU
def test_pull_names_unsaved_changes_and_commit_recovers_without_local_commits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    local, peer = _init_diverged_mq_repos(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(local))
    monkeypatch.chdir(tmp_path)
    theirs = entry_path(peer, "20260831-101752-001.md")
    theirs.write_text(theirs.read_text(encoding="utf-8").replace("同じ項目", "相手の編集"), encoding="utf-8")
    git_repository.run_git(peer, "commit", "-am", "edit")
    git_repository.run_git(peer, "push")
    entry = entry_path(local, "20260831-101752-001.md")
    edited = entry.read_text(encoding="utf-8").replace("同じ項目", "手元の編集")
    entry.write_text(edited, encoding="utf-8")

    assert background_sync.run(local) is False
    background_sync.warn_if_unhealthy(local)
    warned = capsys.readouterr().err
    with pytest.raises(SystemExit, match="1"):
        atk.main(["wi", "pull"], home=tmp_path)
    pulled = capsys.readouterr().err

    for message in (warned, pulled):
        assert "無視対象" not in message
        assert "共有先で変わったファイルに未保存の変更がある" in message
        assert f"`{shlex.join(['git', '-C', str(local), 'status'])}`" in message and "`atk wi commit`" in message
        assert "認証" not in message and "通信" not in message
    assert entry.read_text(encoding="utf-8") == edited

    with pytest.raises(SystemExit):
        atk.main(["wi", "commit"], home=tmp_path)
    committed = capsys.readouterr().err
    assert "別の場所での変更と重なり" in committed and "同期が未回復" not in committed
    assert background_sync.read_status(local)["state"] == "synced"
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "pull"], home=tmp_path)
    assert git_repository.git_output(local, "status", "--porcelain") == ""
    assert git_repository.git_output(local, "rev-list", "--count", "HEAD..@{u}") == "0"
    assert any("手元の編集" in path.read_text(encoding="utf-8") for path in local.rglob("*") if path.suffix == ".md")


@REAL_GIT_CPU
def test_pull_failure_with_unrelated_unsaved_changes_is_not_blamed_on_them(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local, peer = _init_diverged_mq_repos(tmp_path)
    _finish_entry(peer, "2026-08-31T04:00:00Z")
    git_repository.run_git(peer, "push")
    (local / "memo.txt").write_text("書きかけ\n", encoding="utf-8")
    original = _wi_sync.run_git

    def run_git(args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None:
        if args[0] == "merge":
            raise subprocess.CalledProcessError(128, ["git", *args], stderr="fatal: disk full\n")
        original(args, cwd, forward_error_output=forward_error_output)

    with _atk_git_sync.repo_lock(local), pytest.raises(subprocess.CalledProcessError):
        _atk_git_sync.pull(local, run_git=run_git)

    message = capsys.readouterr().err
    assert "disk full" in message and "未保存の変更がある" not in message
