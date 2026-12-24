import json
import pathlib
import shutil
import signal
import subprocess
import sys

import pytest
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402
    import update_dotfiles_runtime  # noqa: E402
    from update_dotfiles_test_helpers import (  # noqa: E402
        _REAL_UPDATE_GIT_WITH_RECOVERY,
        _REPOSITORY_ATK_BIN,
        _create_git_pair,
        _dirty_snapshot,
        _git,
        _patch_real_pull,
        _prepare_dirty,
    )
    from update_dotfiles_test_helpers import _own_git_process_scan as _own_git_process_scan  # noqa: E402
    from update_dotfiles_test_helpers import _real_stash_runtime as _real_stash_runtime  # noqa: E402
    from update_dotfiles_test_helpers import _separate_git_recovery as _separate_git_recovery  # noqa: E402

pytestmark = [pytest.mark.usefixtures("own_process_tree", "real_stash_runtime"), pytest.mark.timeout(120)]

_RUNNER = f"""
import json, os, pathlib, signal, subprocess, sys
sys.path[:0] = [{str(pathlib.Path(update_dotfiles.__file__).parent)!r}, {str(_REPOSITORY_ATK_BIN.parents[1])!r}, \
{str(_REPOSITORY_ATK_BIN.parent)!r}]
import update_dotfiles_git, update_dotfiles_process, update_dotfiles_runtime
local, points = pathlib.Path(sys.argv[1]), []
stop = sys.argv[2]
update_dotfiles_runtime.DOTFILES_ROOT = local
change = update_dotfiles_process.run_git_change

def reach(point):
    points.append(point)
    if point == stop:
        os.kill(os.getpid(), signal.SIGKILL)

def pull(*_arguments, **_options):
    reach("before-fetch")
    subprocess.run(["git", "-C", str(local), "fetch", "--quiet"], check=True, env=update_dotfiles_runtime.git_env())
    reach("after-fetch")
    return 0

def changed(*arguments, **options):
    number = len(points)
    reach(f"{{number}}-before-{{arguments[0]}}")
    result = change(*arguments, **options)
    if arguments[0] == "update-ref":
        reach(f"{{number}}-after-{{arguments[0]}}")
    return result

update_dotfiles_process.run_git_pull = pull
update_dotfiles_process.run_git_change = changed
code = update_dotfiles_git.update_git_with_recovery(1, 4, timeout=60)
print(json.dumps([code, points]))
"""


def _update(local: pathlib.Path, stop: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", _RUNNER, str(local), stop],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="実SIGKILLによる強制停止はPOSIX上で検証する")
def test_forced_stop_at_any_step_keeps_unrelated_changes_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    template, seed, _remote = _create_git_pair(tmp_path)
    for name in ("upstream.txt", "removed.txt"):
        (seed / name).write_text("base\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "files")
    _git(seed, "push")
    _git(template, "pull", "--quiet")
    (template / "committed.txt").write_text("手元のcommit\n", encoding="utf-8")
    _git(template, "add", ".")
    _git(template, "commit", "-m", "local")
    (seed / "upstream.txt").write_text("更新後\n", encoding="utf-8")
    (seed / "added.txt").write_text("追加\n", encoding="utf-8")
    _git(seed, "rm", "--quiet", "removed.txt")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "upstream")
    _git(seed, "push")
    _prepare_dirty(template)
    names = ("staged.txt", "tracked.txt", "untracked.txt")
    contents = {name: (template / name).read_bytes() for name in names}

    def assert_kept(local: pathlib.Path) -> None:
        assert {name: (local / name).read_bytes() for name in names} == contents
        assert _git(local, "show", ":staged.txt") == "staged"
        assert _git(local, "show", ":tracked.txt") == "base"
        assert not _git(local, "for-each-ref", "refs/worktree", "refs/stash", "refs/heads/update-dotfiles-*")

    probe = tmp_path / "probe"
    shutil.copytree(template, probe)
    completed = _update(probe, "")
    code, points = json.loads(completed.stdout.splitlines()[-1])
    assert code == 0, completed.stderr
    assert_kept(probe)
    subjects = _git(probe, "log", "--format=%s")
    assert any("update-ref" in point for point in points)

    for number, point in enumerate(points):
        local = tmp_path / f"stopped-{number}"
        shutil.copytree(template, local)
        assert _update(local, point).returncode == -signal.SIGKILL, point
        assert_kept(local)
        with monkeypatch.context() as patcher:
            patcher.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
            _patch_real_pull(patcher, local)
            assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0, point
        assert_kept(local)
        assert _git(local, "log", "--format=%s") == subjects
        assert _dirty_snapshot(local)[2:] == _dirty_snapshot(probe)[2:], point
        assert not (local / "removed.txt").exists()
        shutil.rmtree(local)


def test_worktree_left_half_created_by_a_stopped_git_does_not_block_the_next_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    for repository, name in ((local, "local"), (seed, "upstream")):
        (repository / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
        _git(repository, "add", ".")
        _git(repository, "commit", "-m", name)
    _git(seed, "push")
    scratch = local / ".git" / "update-dotfiles-worktree"
    _git(local, "worktree", "add", "--quiet", "--detach", str(scratch))
    (local / ".git" / "worktrees" / scratch.name / "locked").write_text("initializing", encoding="utf-8")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    _patch_real_pull(monkeypatch, local)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0

    assert _git(local, "log", "--format=%s").splitlines()[:2] == ["local", "upstream"]
    assert len(_git(local, "worktree", "list").splitlines()) == 1


@pytest.mark.windows
def test_files_written_by_a_stopped_update_do_not_block_the_next_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    (seed / "removed.txt").write_text("base\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "files")
    _git(seed, "push")
    _git(local, "pull", "--quiet")
    _git(seed, "rm", "--quiet", "removed.txt")
    for name, content in (("tracked.txt", "更新後\n"), ("追加 1.txt", "追加\n"), ("later.txt", "後\n")):
        (seed / name).write_text(content, encoding="utf-8", newline="\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "upstream")
    _git(seed, "push")
    for name in ("tracked.txt", "追加 1.txt"):
        shutil.copyfile(seed / name, local / name)
    (local / "removed.txt").unlink()
    (local / "memo.txt").write_text("手元\n", encoding="utf-8")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    _patch_real_pull(monkeypatch, local)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0

    assert _git(local, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")
    assert _git(local, "status", "--porcelain") == "?? memo.txt"
    assert not _git(local, "for-each-ref", "refs/worktree", "refs/heads/update-dotfiles-*")


@pytest.mark.parametrize("history", ["linear", "merge", "merge-without-upstream", "rewound-upstream", "already-applied"])
def test_local_commits_are_ordered_as_pull_rebase_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, history: str
) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)

    def commit(repository: pathlib.Path, name: str) -> None:
        (repository / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
        _git(repository, "add", ".")
        _git(repository, "commit", "-m", name)

    if history == "rewound-upstream":
        commit(seed, "dropped")
        _git(seed, "push")
        _git(local, "pull", "--quiet")
    commit(local, "first")
    if history.startswith("merge"):
        _git(local, "switch", "--quiet", "-c", "side", "HEAD^")
        commit(local, "side")
        _git(local, "switch", "--quiet", "master")
        _git(local, "merge", "--quiet", "--no-ff", "-m", "merged", "side")
    commit(local, "last")
    if history == "rewound-upstream":
        _git(seed, "reset", "--quiet", "--hard", "HEAD^")
        _git(seed, "push", "--force")
    elif history != "merge-without-upstream":
        commit(seed, "first" if history == "already-applied" else "upstream")
        _git(seed, "push")
    expected = tmp_path / "expected"
    shutil.copytree(local, expected)
    _git(expected, "pull", "--rebase", "--quiet")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    _patch_real_pull(monkeypatch, local)

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0

    form = "--format=%s %T %an %ad"
    assert _git(local, "log", form) == _git(expected, "log", form)
    assert _git(local, "status", "--porcelain") == ""
    assert len(_git(local, "worktree", "list").splitlines()) == 1
