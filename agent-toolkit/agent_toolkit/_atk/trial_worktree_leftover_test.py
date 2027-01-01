import contextlib
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable

import pytest

from agent_toolkit._atk import trial_git, trial_worktree
from agent_toolkit._atk.managed_temp import paths, trial_registry
from agent_toolkit._common import process_identity
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.trial_worktree_support import SUBMODULE, assert_removed, one_retry, target, wait_gone
from agent_toolkit._testing.trial_worktree_support import add_submodule_fixture as add_submodule_fixture
from agent_toolkit._testing.trial_worktree_support import repo_fixture as repo_fixture
from agent_toolkit._testing.trial_worktree_support import scan_processes_fixture as scan_processes_fixture
from agent_toolkit._testing.trial_worktree_support import template_fixture as template_fixture

pytestmark = [pytest.mark.windows, pytest.mark.usefixtures("leaf_git_commands")]

_posix = pytest.mark.skipif(os.name != "posix", reason="POSIXのディレクトリの権限で削除を妨げる")


def _abandoned(repo: pathlib.Path, *, hold: bool = False, discard: bool = False) -> trial_registry.Trial:
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity
        trial = trial_worktree.create(repo, target(), hold=hold, discard=discard, owner=identity)
        owner.communicate()
    wait_gone(identity)
    return trial


def _age(trial: trial_registry.Trial, seconds: int) -> None:
    file = trial_registry.record_file(paths.state_root(), trial.id)
    value = json.loads(file.read_text(encoding="utf-8"))
    file.write_text(json.dumps({**value, "inactive_since": value["inactive_since"] - seconds}), encoding="utf-8")


def _commit_and_leave(trial: trial_registry.Trial, content: str = "試行の成果") -> str:
    start = git_repository.git_output(trial.path, "rev-parse", "HEAD")
    (trial.path / "tracked.txt").write_text(content, encoding="utf-8")
    left = git_repository.commit_all(trial.path, content)
    if trial.ref:
        git_repository.run_git(trial.path, "reset", "--hard", start)
    else:
        git_repository.run_git(trial.path, "checkout", "--detach", start)
    return left


def _archived_content(repo: pathlib.Path, trial: trial_registry.Trial, commit: str) -> str:
    git_repository.run_git(repo, "reflog", "expire", "--expire=now", "--all")
    git_repository.run_git(repo, "gc", "--prune=now")
    git_repository.run_git(repo, "merge-base", "--is-ancestor", commit, f"refs/atk-trial-archive/{trial.id}")
    return git_repository.git_output(repo, "show", f"{commit}:tracked.txt")


@pytest.mark.parametrize("branch", [False, True])
def test_commit_left_behind_head_is_kept_until_discarded(repo: pathlib.Path, branch: bool) -> None:
    trial = trial_worktree.create(repo, target(), branch=branch)
    first = _commit_and_leave(trial, "1つ目")
    second = _commit_and_leave(trial, "2つ目")
    for result in (trial_worktree.finish(trial.id), one_retry()):
        assert not result.removed and first in result.reason and second in result.reason
    result = trial_worktree.finish(trial.id, discard=True)
    assert result.removed and result.archive is not None
    assert set(result.archive["commits"].split()) == {first, second}
    assert_removed(repo, trial)
    assert _archived_content(repo, trial, first) == "1つ目"
    assert _archived_content(repo, trial, second) == "2つ目"


@pytest.mark.parametrize("missing", [False, True])
def test_expired_sweep_archives_commit_left_behind_head(repo: pathlib.Path, missing: bool) -> None:
    trial = _abandoned(repo)
    left = _commit_and_leave(trial)
    assert not one_retry().removed
    if missing:
        shutil.rmtree(trial.path)
    _age(trial, 7 * 86400)
    result = one_retry()
    assert result.removed, result.reason
    assert_removed(repo, trial)
    assert _archived_content(repo, trial, left) == "試行の成果"


def test_commit_kept_by_a_ref_does_not_hold_the_trial(repo: pathlib.Path) -> None:
    trial = trial_worktree.create(repo, target())
    left = _commit_and_leave(trial)
    git_repository.run_git(repo, "branch", "kept", left)
    result = trial_worktree.finish(trial.id)
    assert result.removed and result.archive is None


@pytest.mark.parametrize("missing", [False, True])
def test_commit_left_after_discard_was_recorded_is_kept(repo: pathlib.Path, missing: bool) -> None:
    trial = trial_worktree.create(repo, target())
    first = _commit_and_leave(trial, "捨てる")
    git_repository.run_git(repo, "worktree", "lock", str(trial.path))
    assert "ロック" in trial_worktree.finish(trial.id, discard=True).reason
    later = _commit_and_leave(trial, "後から作った")
    git_repository.run_git(repo, "worktree", "unlock", str(trial.path))
    if missing:
        shutil.rmtree(trial.path)
        _age(trial, 8 * 86400)
    result = one_retry()
    assert not result.removed and later in result.reason and first not in result.reason
    assert git_repository.git_output(repo, "show", f"{later}:tracked.txt") == "後から作った"
    git_repository.run_git(repo, "branch", "kept", later)
    assert one_retry().removed
    assert _archived_content(repo, trial, first) == "捨てる"


def test_ref_made_outside_after_discard_was_recorded_does_not_hold_the_trial(repo: pathlib.Path) -> None:
    trial = trial_worktree.create(repo, target())
    left = _commit_and_leave(trial)
    (trial.path / "note.txt").write_text("未追跡", encoding="utf-8")
    git_repository.run_git(repo, "worktree", "lock", str(trial.path))
    assert "ロック" in trial_worktree.finish(trial.id, discard=True).reason
    git_repository.run_git(repo, "worktree", "unlock", str(trial.path))
    git_repository.run_git(repo, "branch", "kept", left)
    result = trial_worktree.finish(trial.id, discard=True)
    assert result.removed, result.reason


@pytest.fixture(name="submodule_trial")
def _submodule_trial_fixture(repo: pathlib.Path, add_submodule: Callable[[str], None]) -> trial_registry.Trial:
    add_submodule("sub")
    trial = trial_worktree.create(repo, target(), branch=True)
    git_repository.run_git(trial.path, *SUBMODULE, "update", "--init", "sub")
    return trial


def test_integrated_submodule_commit_is_kept_until_pushed(repo: pathlib.Path, submodule_trial: trial_registry.Trial) -> None:
    trial = submodule_trial
    sub = trial.path / "sub"
    (sub / "sub.txt").write_text("未プッシュ", encoding="utf-8")
    left = git_repository.commit_all(sub, "未プッシュ")
    git_repository.commit_all(trial.path, "サブモジュールを進める")
    assert trial.ref
    git_repository.run_git(repo, "merge", "--ff-only", trial.ref)
    result = trial_worktree.finish(trial.id)
    assert not result.removed and left in result.reason
    git_repository.run_git(sub, "push", "origin", "HEAD:refs/heads/work")
    result = trial_worktree.finish(trial.id)
    assert result.removed, result.reason


def test_unchanged_submodule_absent_from_its_origin_branches_does_not_hold_the_trial(
    submodule_trial: trial_registry.Trial,
) -> None:
    trial = submodule_trial
    sub = trial.path / "sub"
    for ref in git_repository.git_output(sub, "for-each-ref", "--format=%(refname)").splitlines():
        git_repository.run_git(sub, "update-ref", "--no-deref", "-d", ref)
    result = trial_worktree.finish(trial.id)
    assert result.removed, result.reason


@pytest.mark.parametrize("branch", [False, True])
def test_commit_only_in_a_submodule_is_kept_until_discarded(submodule_trial: trial_registry.Trial, branch: bool) -> None:
    trial = submodule_trial
    sub = trial.path / "sub"
    start = git_repository.git_output(sub, "rev-parse", "HEAD")
    if branch:
        git_repository.run_git(sub, "checkout", "-b", "work")
    (sub / "sub.txt").write_text("サブモジュールの成果", encoding="utf-8")
    left = git_repository.commit_all(sub, "サブモジュールの成果")
    git_repository.run_git(sub, "checkout", "--detach", start)
    result = trial_worktree.finish(trial.id)
    assert not result.removed and left in result.reason
    _age(trial, 7 * 86400)
    assert not one_retry().removed
    result = trial_worktree.finish(trial.id, discard=True)
    assert result.removed and result.archive is not None and "omitted" in result.archive


@pytest.mark.parametrize("case", ["clean", "changed", "missing", "recorded"])
def test_deinitialized_submodule_keeps_local_history(
    repo: pathlib.Path, submodule_trial: trial_registry.Trial, case: str
) -> None:
    trial = submodule_trial
    sub = trial.path / "sub"
    admin = pathlib.Path(git_repository.git_output(sub, "rev-parse", "--absolute-git-dir"))
    start = git_repository.git_output(sub, "rev-parse", "HEAD")
    left = None
    if case != "clean":
        (sub / "sub.txt").write_text("成果", encoding="utf-8")
        left = git_repository.commit_all(sub, "成果")
        git_repository.run_git(sub, "checkout", "--detach", start)
    git_repository.run_git(trial.path, *SUBMODULE, "deinit", "sub")
    result = trial_worktree.finish(trial.id)
    if left is not None:
        assert not result.removed and left in result.reason
        if case == "recorded":
            git_repository.run_git(repo, "worktree", "lock", str(trial.path))
            assert "ロック" in trial_worktree.finish(trial.id, discard=True).reason
            git_repository.run_git(repo, "worktree", "unlock", str(trial.path))
            shutil.rmtree(trial.path)
            _age(trial, 8 * 86400)
            assert one_retry().removed
            assert_removed(repo, trial)
            return
        if case == "missing":
            shutil.rmtree(trial.path)
        _age(trial, 8 * 86400)
        assert not one_retry().removed
        assert git_repository.git_output(admin, "show", f"{left}:sub.txt") == "成果"
        result = trial_worktree.finish(trial.id, discard=True)
        assert result.archive and "omitted" in result.archive
    assert result.removed, result.reason


@_posix
@pytest.mark.parametrize("mode", [0o555, 0o000])
@pytest.mark.parametrize("name", ["output.ignored", "output.txt"])
def test_directory_without_permissions_is_removed(repo: pathlib.Path, name: str, mode: int) -> None:
    trial = trial_worktree.create(repo, target(), branch=True)
    cache = trial.path / "cache"
    cache.mkdir()
    (cache / name).write_text("生成物", encoding="utf-8")
    cache.chmod(mode)
    result = trial_worktree.finish(trial.id, discard=True)
    assert result.removed, result.reason
    assert_removed(repo, trial)
    assert not trial_registry.files(paths.state_root())


def _fail_midway(
    monkeypatch: pytest.MonkeyPatch, repo: pathlib.Path, trial: trial_registry.Trial, *, read_only: bool = False
) -> None:
    cache = trial.path / "cache"
    cache.mkdir()
    (cache / "output.ignored").write_text("生成物", encoding="utf-8")
    if read_only:
        cache.chmod(0o555)
    invoke = trial_git.git

    def block_removal(path, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            (trial.path / ".git").unlink()
            invoke(repo, "worktree", "prune", "--expire=now")
            raise ValueError("Gitの登録を消した後に、ディレクトリを消せない")
        return invoke(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(trial_git, "git", block_removal)
        assert not trial_worktree.finish(trial.id, discard=not read_only).removed
    assert cache.is_dir()
    assert str(trial.path) not in git_repository.git_output(repo, "worktree", "list", "--porcelain")


def _overwrite_keeping_size_and_time(item: pathlib.Path) -> None:
    metadata = item.stat()
    item.write_bytes(b"x" * metadata.st_size)
    os.utime(item, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))


@pytest.mark.parametrize("read_only", [False, pytest.param(True, marks=_posix)])
@pytest.mark.parametrize("sweep", [False, True])
def test_retry_removes_what_a_failed_git_removal_left(
    repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, sweep: bool, read_only: bool
) -> None:
    trial = trial_worktree.create(repo, target(), branch=True)
    _fail_midway(monkeypatch, repo, trial, read_only=read_only)
    result = one_retry() if sweep else trial_worktree.finish(trial.id)
    assert result.removed, result.reason
    assert_removed(repo, trial)
    assert not trial_registry.files(paths.state_root())


def _stop_git_removal(
    monkeypatch: pytest.MonkeyPatch, trial: trial_registry.Trial, *removed: str, discard: bool = True
) -> None:
    for name in ("first", "second"):
        (trial.path / "cache.ignored" / name).mkdir(parents=True)
        (trial.path / "cache.ignored" / name / "output").write_text("生成物", encoding="utf-8")
    nested = trial.path / "cache.ignored" / "second" / ".git"
    nested.mkdir()
    (nested / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    invoke = trial_git.git

    def stop(path, *args, **kwargs):
        if args[:2] != ("worktree", "remove"):
            return invoke(path, *args, **kwargs)
        for name in removed:
            item = trial.path / name
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
        raise ValueError("Gitの登録を消す前に止まった")

    with monkeypatch.context() as patch:
        patch.setattr(trial_git, "git", stop)
        assert not trial_worktree.finish(trial.id, discard=discard).removed


@pytest.mark.parametrize("sweep", [False, True])
@pytest.mark.parametrize(
    "removed",
    [(".git", "tracked.txt"), ("tracked.txt",), (".gitignore",), ("cache.ignored/first",), ("cache.ignored",), (".",)],
    ids=["git", "tracked", "ignore-rules", "ignored-part", "ignored", "all"],
)
def test_retry_finishes_a_git_removal_stopped_before_unregistering(
    repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, removed: tuple[str, ...], sweep: bool
) -> None:
    trial = trial_worktree.create(repo, target(), branch=True)
    _stop_git_removal(monkeypatch, trial, *removed, discard=False)
    for item in (trial.path / "new.ignored", trial.path / ".gitignore"):
        if not trial.path.exists():
            continue
        original = item.read_bytes() if item.exists() else None
        item.write_text("後発", encoding="utf-8")
        assert not one_retry().removed
        assert not trial_worktree.finish(trial.id, discard=True).removed
        assert item.read_text(encoding="utf-8") == "後発"
        if original is None:
            item.unlink()
        else:
            item.write_bytes(original)
    result = one_retry() if sweep else trial_worktree.finish(trial.id)
    assert result.removed, result.reason
    assert_removed(repo, trial)
    assert not trial_registry.files(paths.state_root())


@pytest.mark.parametrize(
    ("removed", "declared"),
    [((), False), ((), True), ((".git", "tracked.txt"), False), ((".",), False)],
    ids=["nothing", "nothing-declared", "git", "all"],
)
def test_explicit_discard_after_a_stopped_removal_returns_the_archive(
    repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, removed: tuple[str, ...], declared: bool
) -> None:
    trial = trial_worktree.create(repo, target(), branch=True, discard=declared)
    (trial.path / "tracked.txt").write_text("控え", encoding="utf-8")
    _stop_git_removal(monkeypatch, trial, *removed, discard=not declared)
    result = trial_worktree.finish(trial.id, discard=True)
    assert result.removed and result.archive, result.reason
    assert git_repository.git_output(repo, "show", f"{result.archive['ref']}:tracked.txt") == "控え"
    assert_removed(repo, trial)


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("removed", ["tracked.txt", ".git"])
def test_submodule_index_changed_after_a_stopped_removal_is_kept(
    monkeypatch: pytest.MonkeyPatch, submodule_trial: trial_registry.Trial, removed: str, changed: bool
) -> None:
    trial = submodule_trial
    _stop_git_removal(monkeypatch, trial, removed)
    if changed:
        item = trial.path / "sub" / "sub.txt"
        original = item.read_bytes()
        item.write_text("後発", encoding="utf-8")
        git_repository.run_git(trial.path / "sub", "add", "sub.txt")
        item.write_bytes(original)
    assert one_retry().removed is not changed


@pytest.mark.parametrize("change", ["staged", "commit", "locked"])
def test_git_state_changed_after_a_stopped_removal_is_kept(
    repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    trial = trial_worktree.create(repo, target(), branch=True)
    _stop_git_removal(monkeypatch, trial, "tracked.txt")
    if change == "locked":
        git_repository.run_git(repo, "worktree", "lock", str(trial.path))
    else:
        oid = git_repository.git_output(repo, "rev-parse", "HEAD:.gitignore")
        git_repository.run_git(trial.path, "update-index", "--cacheinfo", f"100644,{oid},tracked.txt")
    if change == "commit":
        git_repository.run_git(trial.path, "commit", "-m", "後発")
    for result in (one_retry(), trial_worktree.finish(trial.id, discard=True)):
        assert not result.removed
    assert (trial.path / "cache.ignored" / "first" / "output").exists()


@_posix
@pytest.mark.parametrize(("mode", "removed"), [(0o644, True), (0o744, False)])
def test_only_write_permission_added_by_removal_is_accepted(
    repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: int, removed: bool
) -> None:
    trial = trial_worktree.create(repo, target(), branch=True)
    item = trial.path / "read-only.ignored"
    item.write_text("生成物", encoding="utf-8")
    item.chmod(0o444)
    _fail_midway(monkeypatch, repo, trial)
    item.chmod(mode)
    assert one_retry().removed is removed


@pytest.mark.parametrize("name", ["new.txt", "tracked.txt", "cache/output.ignored"])
def test_retry_preserves_changes_in_leftover(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    trial = trial_worktree.create(repo, target(), branch=True)
    _fail_midway(monkeypatch, repo, trial)
    (trial.path / ".gitignore").unlink()
    item = trial.path / name
    if name == "tracked.txt":
        _overwrite_keeping_size_and_time(item)
    else:
        item.write_text("後発", encoding="utf-8")
    later = item.read_bytes()
    assert not one_retry().removed
    assert not trial_worktree.finish(trial.id, discard=True).removed
    assert item.read_bytes() == later
    item.unlink()
    assert one_retry().removed
    assert_removed(repo, trial)


def test_directory_put_in_place_of_the_leftover_is_kept(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trial = trial_worktree.create(repo, target(), branch=True)
    _fail_midway(monkeypatch, repo, trial)
    trial.path.rename(trial.path.with_name("moved"))
    trial.path.mkdir()
    (trial.path / "other.txt").write_text("別の作業", encoding="utf-8")
    result = trial_worktree.finish(trial.id, discard=True)
    assert not result.removed and str(trial.path) in result.reason
    assert (trial.path / "other.txt").read_text(encoding="utf-8") == "別の作業"
    shutil.rmtree(trial.path)
    assert trial_worktree.finish(trial.id, discard=True).removed
    assert_removed(repo, trial)


def test_directory_made_after_the_removal_is_kept_while_the_ref_remains(
    repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trial = trial_worktree.create(repo, target(), branch=True)

    def fail(*_args: object) -> None:
        raise OSError("refを消せない")

    with monkeypatch.context() as patch:
        patch.setattr(trial_git, "delete_ref", fail)
        assert not trial_worktree.finish(trial.id).removed
    trial.path.mkdir()
    (trial.path / "other.txt").write_text("別の作業", encoding="utf-8")
    monkeypatch.setattr(trial_worktree, "_directory_id", lambda _path: _reused_directory_id(trial))
    assert not one_retry().removed
    assert (trial.path / "other.txt").read_text(encoding="utf-8") == "別の作業"


def _reused_directory_id(trial: trial_registry.Trial) -> tuple[int, int]:
    return trial_registry.load(trial_registry.record_file(paths.state_root(), trial.id)).directory or (0, 0)


def test_held_disposable_trial_is_removed_only_after_seven_days(repo: pathlib.Path) -> None:
    trial = _abandoned(repo, hold=True, discard=True)
    (trial.path / "note.txt").write_text("試験の出力", encoding="utf-8")
    assert not one_retry().removed
    _age(trial, 7 * 86400 - 60)
    assert not one_retry().removed
    _age(trial, 60)
    result = one_retry()
    assert result.removed and result.archive is None
    assert_removed(repo, trial)


@pytest.mark.parametrize("sweep", [False, True])
@pytest.mark.parametrize("case", ["unchanged", "overwrite", "nested"])
def test_retry_checks_deinitialized_submodule_files(repo, submodule_trial, sweep, case):
    trial = submodule_trial
    git_repository.run_git(trial.path, *SUBMODULE, "deinit", "sub")
    sub = trial.path / "sub"
    (sub / "dir").mkdir()
    note = sub / "note"
    note.write_text("処分対象", encoding="utf-8")
    git_repository.run_git(repo, "worktree", "lock", str(trial.path))
    assert "ロック" in trial_worktree.finish(trial.id, discard=True).reason
    item = sub / "dir" / "new" if case == "nested" else note
    if case != "unchanged":
        item.write_text("後発", encoding="utf-8")
    git_repository.run_git(repo, "worktree", "unlock", str(trial.path))

    result = one_retry() if sweep else trial_worktree.finish(trial.id, discard=True)
    if case == "unchanged":
        assert result.removed, result.reason
        assert_removed(repo, trial)
    else:
        assert not result.removed
        assert item.read_text(encoding="utf-8") == "後発"


@pytest.mark.parametrize("sweep", [False, True])
@pytest.mark.parametrize("case", ["unchanged", "overwrite", "replace", "new"])
def test_retry_checks_ignored_directory_after_git_registration_and_ignore_rules_are_lost(repo, monkeypatch, sweep, case):
    (repo / ".gitignore").write_text("cache/\n", encoding="utf-8")
    git_repository.commit_all(repo, "ignore cache")
    trial = trial_worktree.create(repo, target(), branch=True)
    _fail_midway(monkeypatch, repo, trial)
    (trial.path / ".gitignore").unlink()
    item = trial.path / "cache" / ("new" if case == "new" else "output.ignored")
    if case == "new":
        item.write_text("後発", encoding="utf-8")
    elif case == "overwrite":
        item.write_bytes(b"x" * item.stat().st_size)
    elif case == "replace":
        replacement = item.with_name("replacement")
        shutil.copy2(item, replacement)
        _overwrite_keeping_size_and_time(replacement)
        replacement.replace(item)
    later = item.read_bytes() if case != "unchanged" else b""

    result = one_retry() if sweep else trial_worktree.finish(trial.id, discard=True)
    if case == "unchanged":
        assert result.removed, result.reason
        assert_removed(repo, trial)
    else:
        assert not result.removed
        assert item.read_bytes() == later


def test_ignored_junction_keeps_its_target(repo, tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windowsのジャンクションを調べる")
    import _winapi  # noqa: PLC0415

    trial = trial_worktree.create(repo, target())
    cache = trial.path / "cache.ignored"
    cache.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    kept = outside / "kept"
    kept.write_text("outside", encoding="utf-8")
    _winapi.CreateJunction(str(outside), str(cache / "link"))
    assert "ジャンクション" in trial_worktree.finish(trial.id, discard=True).reason
    assert kept.read_text(encoding="utf-8") == "outside"


@pytest.mark.skipif(os.name != "posix", reason="UnixソケットとFIFOを使う")
@pytest.mark.parametrize("sweep", [False, True])
@pytest.mark.parametrize("case", ["unchanged", "replace", "new"])
def test_ignored_special_files(repo, sweep, case):
    trial = trial_worktree.create(repo, target())
    cache = trial.path / "cache.ignored"
    cache.mkdir()

    def generate(name):
        os.mkfifo(cache / f"{name}.fifo")
        with contextlib.chdir(cache), socket.socket(socket.AF_UNIX) as server:
            server.bind(f"{name}.sock")

    generate("closed")
    git_repository.run_git(repo, "worktree", "lock", str(trial.path))
    assert "ロック" in trial_worktree.finish(trial.id, discard=True).reason
    if case == "replace":
        generate("other")
        for suffix in ("fifo", "sock"):
            (cache / f"other.{suffix}").replace(cache / f"closed.{suffix}")
    if case == "new":
        generate("new")
    git_repository.run_git(repo, "worktree", "unlock", str(trial.path))
    result = one_retry() if sweep else trial_worktree.finish(trial.id, discard=True)
    if case == "unchanged":
        assert result.removed, result.reason
        assert_removed(repo, trial)
    else:
        assert not result.removed
        assert (cache / "closed.sock").is_socket()
        assert (cache / "closed.fifo").is_fifo()
