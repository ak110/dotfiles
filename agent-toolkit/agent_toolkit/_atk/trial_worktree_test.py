import argparse
import errno
import json
import os
import pathlib
import shlex
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from agent_toolkit._atk import trial_git, trial_worktree, worktree_usage
from agent_toolkit._atk.managed_temp import paths, trial_registry
from agent_toolkit._common import commit_hook_environment, plugin_environment, process_identity, session_activity
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import worktrees
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.trial_worktree_support import CLAUDE_BASH_HEAD as _CLAUDE_BASH_HEAD
from agent_toolkit._testing.trial_worktree_support import OVERLONG_WORD, assert_overlong_shell_body
from agent_toolkit._testing.trial_worktree_support import assert_removed as _assert_removed
from agent_toolkit._testing.trial_worktree_support import claude_bash_body as _claude_bash_body
from agent_toolkit._testing.trial_worktree_support import one_retry as _one_retry
from agent_toolkit._testing.trial_worktree_support import repo_fixture as repo_fixture
from agent_toolkit._testing.trial_worktree_support import retry as _retry
from agent_toolkit._testing.trial_worktree_support import scan_processes_fixture as scan_processes_fixture
from agent_toolkit._testing.trial_worktree_support import target as _target
from agent_toolkit._testing.trial_worktree_support import template_fixture as template_fixture
from agent_toolkit._testing.trial_worktree_support import wait_gone as _wait_gone

pytestmark = [pytest.mark.windows, pytest.mark.usefixtures("leaf_git_commands")]


class _Interrupted(Exception):
    pass


def _interrupt_after(monkeypatch: pytest.MonkeyPatch, verb: str) -> None:
    invoke = trial_git.git

    def interrupt_after(repo: pathlib.Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        result = invoke(repo, *args, **kwargs)
        if args[:2] == ("worktree", verb):
            raise _Interrupted(verb)
        return result

    monkeypatch.setattr(trial_git, "git", interrupt_after)


@pytest.mark.parametrize(("branch", "hold"), [(False, False), (True, False), (True, True)])
def test_interrupted_creation_recovers_only_the_unfinished_trial(repo, monkeypatch, branch, hold):
    owner: process_identity.ProcessIdentity | None = None
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as process:
        try:
            owner = process_identity.ProcessIdentity.of(process.pid)
            assert owner is not None and owner.exists()
            with monkeypatch.context() as patch:
                _interrupt_after(patch, "add")
                with pytest.raises(_Interrupted, match="add"):
                    trial_worktree.create(repo, _target(), branch=branch, owner=owner, hold=hold)
            assert not _retry()[0].removed
        finally:
            process.terminate()
    assert owner is not None
    _wait_gone(owner)
    assert _target() in trial_registry.protected_paths(paths.state_root())
    assert _retry() == [trial_worktree.Result(_target(), True)]
    assert not _target().exists()
    assert git_repository.git_output(repo, "for-each-ref", "--format=%(refname)", "refs/heads") == "refs/heads/main"
    assert [entry.path for entry in worktrees.list_worktrees(repo)] == [repo]
    assert not _retry()


def test_retry_does_not_remove_replacement_worktree_without_registration_proof(repo, monkeypatch):
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as owner:
        try:
            identity = process_identity.ProcessIdentity.of(owner.pid)
            assert identity is not None
            with monkeypatch.context() as patch:
                _interrupt_after(patch, "add")
                with pytest.raises(_Interrupted):
                    trial_worktree.create(repo, _target(), owner=identity)
        finally:
            owner.terminate()
    _wait_gone(identity)
    git_repository.run_git(repo, "worktree", "unlock", str(_target()))
    git_repository.run_git(repo, "worktree", "remove", str(_target()))
    git_repository.run_git(repo, "worktree", "add", "--detach", str(_target()))
    outcome = _one_retry()
    assert not outcome.removed and "証拠" in outcome.reason
    assert _target().is_dir()
    assert _target() in trial_registry.protected_paths(paths.state_root())


@pytest.mark.parametrize("unknown", [False, True])
def test_incomplete_creation_retains_ref_until_child_releases_uncreated_path(repo, monkeypatch, unknown):
    target = _target()
    invoke = trial_git.git

    def interrupt_before_add(path, *args, **kwargs):
        if args[:2] == ("worktree", "add"):
            raise _Interrupted
        return invoke(path, *args, **kwargs)

    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as owner:
        try:
            identity = process_identity.ProcessIdentity.of(owner.pid)
            assert identity is not None
            with monkeypatch.context() as patch:
                patch.setattr(trial_git, "git", interrupt_before_add)
                with pytest.raises(_Interrupted):
                    trial_worktree.create(repo, target, branch=True, hold=True, owner=identity)
        finally:
            owner.terminate()
    _wait_gone(identity)
    refs = git_repository.git_output(repo, "for-each-ref", "--format=%(refname)", "refs/heads/atk-trial/")
    assert refs and not target.exists()

    def observe(*, trial=False):
        if unknown:
            return iter(())
        return iter([(target, "作成中のGit子プロセス")])

    with monkeypatch.context() as patch:
        patch.setattr(worktree_usage, "_external_process_paths", observe)
        patch.setattr(session_activity, "host_process", lambda: None)
        patch.setattr(session_activity, "host_processes", lambda: ())
        result = _one_retry()
        if unknown:
            assert result.removed
            assert not git_repository.git_output(repo, "for-each-ref", "--format=%(refname)", refs)
            return
        assert not result.removed and "Git子プロセス" in result.reason
        assert git_repository.git_output(repo, "rev-parse", refs) == git_repository.git_output(repo, "rev-parse", "main")
    assert _retry() == [trial_worktree.Result(target, True)]
    assert not git_repository.git_output(repo, "for-each-ref", "--format=%(refname)", "refs/heads/atk-trial/")


def test_ref_checkpoint_retries_without_removing_other_worktrees(repo, monkeypatch):
    trial = trial_worktree.create(repo, _target(), branch=True)
    ref = trial.ref
    assert ref is not None
    oid = git_repository.git_output(repo, "rev-parse", ref)
    with monkeypatch.context() as patch:
        _interrupt_after(patch, "remove")
        with pytest.raises(_Interrupted, match="remove"):
            trial_worktree.finish(trial.id)
    assert not trial.path.exists()
    assert git_repository.git_output(repo, "rev-parse", ref) == oid
    other = _target("other")
    git_repository.run_git(repo, "worktree", "add", str(other), ref.removeprefix("refs/heads/"))
    result = _one_retry()
    assert not result.removed and "使用" in result.reason
    assert other.is_dir()
    assert git_repository.git_output(repo, "rev-parse", ref) == oid
    git_repository.run_git(repo, "worktree", "remove", str(other))
    assert _retry() == [trial_worktree.Result(trial.path, True)]
    _assert_removed(repo, trial)
    assert not _retry()


def test_ref_checkpoint_preserves_a_ref_changed_after_remove(repo, monkeypatch):
    trial = trial_worktree.create(repo, _target(), branch=True)
    ref = trial.ref
    assert ref is not None
    with monkeypatch.context() as patch:
        _interrupt_after(patch, "remove")
        with pytest.raises(_Interrupted):
            trial_worktree.finish(trial.id)
    new_commit = git_repository.commit_all(repo, "mainの後発コミット")
    git_repository.run_git(repo, "update-ref", ref, new_commit)
    result = _one_retry()
    assert not result.removed and "OID" in result.reason
    assert git_repository.git_output(repo, "rev-parse", ref) == new_commit
    assert git_repository.git_output(repo, "rev-parse", "main") == new_commit


def test_ref_checkpoint_preserves_detached_rebase_using_the_ref(repo, monkeypatch):
    trial = trial_worktree.create(repo, _target(), branch=True)
    ref = trial.ref
    assert ref is not None
    (trial.path / "tracked.txt").write_text("試行の変更\n", encoding="utf-8")
    synthetic = git_repository.commit_all(trial.path, "試行の変更")
    (repo / "tracked.txt").write_text("本流の変更\n", encoding="utf-8")
    git_repository.commit_all(repo, "本流の変更")
    with monkeypatch.context() as patch:
        _interrupt_after(patch, "remove")
        with pytest.raises(_Interrupted):
            trial_worktree.finish(trial.id, discard=True)
    other = _target("rebasing")
    git_repository.run_git(repo, "worktree", "add", str(other), ref.removeprefix("refs/heads/"))
    assert git_repository.run_git(other, "rebase", "main", check=False).returncode == 1
    assert git_repository.run_git(other, "symbolic-ref", "--quiet", "HEAD", check=False).returncode == 1
    result = _one_retry()
    assert not result.removed and "Git操作中" in result.reason
    assert git_repository.git_output(repo, "rev-parse", ref) == synthetic
    git_repository.run_git(other, "rebase", "--abort")
    git_repository.run_git(repo, "worktree", "remove", str(other))
    assert _retry() == [trial_worktree.Result(trial.path, True)]
    _assert_removed(repo, trial)


@pytest.mark.parametrize(
    ("kind", "discard"),
    [
        ("tracked", False),
        ("untracked", False),
        ("empty", False),
        ("nested", True),
        ("lock", True),
        ("index-lock", True),
        ("assume-unchanged", True),
        ("shared", True),
    ],
)
def test_preserves_unknown_or_protected_work_even_on_explicit_finish(repo, kind, discard):
    trial = trial_worktree.create(repo, _target(), branch=True)
    target = trial.path
    assert trial.ref is not None
    tracked = target / "tracked.txt"
    if kind == "tracked":
        tracked.write_text("残す変更", encoding="utf-8")
    elif kind == "untracked":
        (target / "untracked.txt").write_text("残す変更", encoding="utf-8")
    elif kind == "empty":
        (target / "new-empty").mkdir()
    elif kind == "nested":
        git_repository.init_repository(target / "nested", commit_message="別の履歴")
    elif kind == "lock":
        git_repository.run_git(repo, "worktree", "lock", str(target))
    elif kind == "index-lock":
        path = pathlib.Path(git_repository.git_output(target, "rev-parse", "--absolute-git-dir"))
        (path / "index.lock").touch()
    elif kind == "shared":
        git_repository.run_git(repo, "symbolic-ref", "refs/heads/shared", trial.ref)
    else:
        tracked.write_text("隠れた変更", encoding="utf-8")
        git_repository.run_git(target, "update-index", "--assume-unchanged", "tracked.txt")
    result = trial_worktree.finish(trial.id, discard=discard)
    assert not result.removed, result
    assert target.is_dir()
    assert git_repository.git_output(repo, "rev-parse", trial.ref) == git_repository.git_output(repo, "rev-parse", "main")
    if kind in {"tracked", "assume-unchanged"}:
        assert tracked.read_text(encoding="utf-8").endswith("変更")


@pytest.mark.parametrize("branch", [False, True])
def test_finish_removes_clean_trial_but_not_main_or_unregistered_worktree(repo, branch):
    unrelated = _target("unregistered")
    git_repository.run_git(repo, "worktree", "add", "--detach", str(unrelated))
    initial = git_repository.git_output(repo, "rev-parse", "main")
    trial = trial_worktree.create(repo, _target("空白を含む trial"), branch=branch)
    assert trial_worktree.finish(trial.id).removed
    _assert_removed(repo, trial)
    assert git_repository.git_output(repo, "rev-parse", "main") == initial
    assert sorted(entry.path for entry in worktrees.list_worktrees(repo)) == sorted([repo, unrelated])


@pytest.mark.skipif(os.name == "nt", reason="Windowsのパスには改行を含められない")
def test_finish_trial_when_git_directory_contains_newline(tmp_path):
    repo = git_repository.init_repository(
        tmp_path / "repo\nwith newline",
        initial_branch="main",
        files={"tracked.txt": "initial\n"},
        commit_message="initial",
    )
    trial = trial_worktree.create(repo, _target(), branch=True)
    assert trial_worktree.finish(trial.id).removed
    _assert_removed(repo, trial)


@pytest.mark.parametrize("later_change", [False, True])
def test_discard_records_exact_synthetic_and_tracked_state(repo, monkeypatch, later_change):
    trial = trial_worktree.create(repo, _target(), branch=True)
    assert trial.ref is not None
    synthetic = git_repository.commit_all(trial.path, "未統合の合成コミット")
    tracked = trial.path / "tracked.txt"
    tracked.write_text("合成コミットに続く差分", encoding="utf-8")
    with monkeypatch.context() as patch:
        invoke = trial_git.git

        def interrupt_before(path, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                raise _Interrupted
            return invoke(path, *args, **kwargs)

        patch.setattr(trial_git, "git", interrupt_before)
        with pytest.raises(_Interrupted):
            trial_worktree.finish(trial.id, discard=True)
    if later_change:
        tracked.write_text("後発の変更", encoding="utf-8")
        result = trial_worktree.finish(trial.id, discard=True)
        assert not result.removed and "処分状態" in result.reason
        assert tracked.read_text(encoding="utf-8") == "後発の変更"
        assert git_repository.git_output(repo, "rev-parse", trial.ref) == synthetic
        assert not _retry()[0].removed
    else:
        assert _retry() == [trial_worktree.Result(trial.path, True)]
        _assert_removed(repo, trial)


@pytest.mark.cpu_limit(1.3, reason="同じ試行をcwdにする実OSプロセスを走査し、離脱後の再試行と対比する")
def test_owner_consumer_hold_and_external_use_each_protect(repo, scan_processes, monkeypatch):
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as consumer:
        try:
            identity = process_identity.ProcessIdentity.of(consumer.pid)
            assert identity is not None
            trial = trial_worktree.create(repo, _target(), hold=True, consumers=(identity,))
            assert "所有" in _retry()[0].reason
            assert "消費" in trial_worktree.finish(trial.id).reason
            assert "消費プロセス" in trial_worktree.finish(trial.id, consumed=True).reason
            assert trial.path.is_dir()
        finally:
            consumer.terminate()
    _wait_gone(identity)
    with monkeypatch.context() as patch:
        patch.setattr(worktree_usage, "_external_process_paths", scan_processes)
        argv = [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)", str(trial.path)]
        with subprocess.Popen(argv, cwd=trial.path, stdout=subprocess.PIPE, text=True, encoding="utf-8") as reader:
            try:
                assert reader.stdout is not None and reader.stdout.readline().strip() == "ready"
                process = psutil.Process(reader.pid)
                observed = SimpleNamespace(
                    pid=reader.pid, info=process.as_dict(attrs=["username"]), cwd=process.cwd, cmdline=process.cmdline
                )
                patch.setattr(psutil, "process_iter", lambda _attrs: iter((observed,)))
                reason, guidance = _retry()[0].reason.splitlines()
                assert guidance == Check.DATA
                assert reason in {
                    f"外部プロセスが使用中: pid={reader.pid}",
                    f"外部プロセスが資源を参照中: pid={reader.pid}",
                }
            finally:
                reader.terminate()
    assert _retry() == [trial_worktree.Result(trial.path, True)]


def test_invocation_references_only_walks_ancestors_for_another_process(monkeypatch):
    caller = os.getpid()
    ancestor = caller + 1
    external = caller + 2
    calls = []

    def parents(process):
        calls.append(process.pid)
        return [SimpleNamespace(pid=ancestor)]

    monkeypatch.setattr(process_identity, "parents", parents)
    refs = trial_worktree._InvocationReferences()
    assert f"外部プロセスが資源を参照中: pid={caller}" in refs
    assert f"外部プロセスが使用中: pid={caller}" not in refs
    assert "外部プロセスが資源を参照中: pid=-1" not in refs
    assert calls == []
    assert f"外部プロセスが資源を参照中: pid={ancestor}" in refs
    assert f"外部プロセスが資源を参照中: pid={external}" not in refs
    assert calls == [caller]


def test_unrelated_and_unreadable_processes_do_not_hold_trial(repo, scan_processes, monkeypatch):
    trial = trial_worktree.create(repo, _target())

    def unreadable():
        raise psutil.AccessDenied(42)

    info = {"username": psutil.Process().username()}
    unrelated = SimpleNamespace(pid=41, info=info, cwd=lambda: str(repo), cmdline=list)
    unknown = SimpleNamespace(pid=42, info=info, cwd=unreadable, cmdline=unreadable)
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter((unrelated, unknown)))
    monkeypatch.setattr(worktree_usage, "_external_process_paths", scan_processes)
    assert trial_worktree.finish(trial.id) == trial_worktree.Result(trial.path, True)


@pytest.mark.skipif(os.name != "posix", reason="POSIXの長すぎるパス要素を実際に解決する")
@pytest.mark.parametrize(
    ("reference", "recheck"),
    [
        ("outside", False),
        ("inside", False),
        ("other-argument", False),
        ("normal-argument", False),
        ("short-command", False),
        ("medium-command", False),
        ("direct", False),
        ("cwd", False),
        ("later-statement", False),
        ("redirection", False),
        ("input", False),
        ("overwritten-output", False),
        ("auxiliary-output", False),
        ("input", True),
        ("overwritten-output", True),
        ("auxiliary-output", True),
        ("outside", True),
        ("later-statement", True),
        ("direct", True),
        ("unknown", False),
        ("unparsable", False),
        ("nested-path", False),
        ("nested-input", False),
        ("nested-path", True),
        ("nested-input", True),
        ("nested-outside", True),
        ("nested-unknown", True),
        ("nested-after-redirect", True),
        ("nested-in-if", True),
    ],
)
def test_trial_recovery_distinguishes_overlong_shell_text_and_trial_directory(
    repo, scan_processes, monkeypatch, reference, recheck
):
    trial = trial_worktree.create(repo, _target(), branch=True)
    directory = trial.path if reference == "inside" else repo
    body = str(directory / ("x" * 5410))
    argv = ["bash", "-ec", f"fixture={body}\n:"]
    if reference == "normal-argument":
        argv = ["bash", str(repo / "job.sh"), body]
    elif reference in {"short-command", "medium-command"}:
        argv[2] = f"cd '{trial.path}' && pytest"
        if reference == "medium-command":
            argv[2] += " # " + "x" * 2500
        assert len(os.fsencode(argv[2])) <= 4096
    elif reference == "direct":
        argv[2] = str(trial.path / "tracked.txt")
    elif reference == "other-argument":
        argv += ["shell", str(trial.path / "tracked.txt")]
    elif reference == "later-statement":
        argv[2] += f"\ncat '{trial.path / 'tracked.txt'}'"
    elif reference in {"redirection", "input", "overwritten-output", "auxiliary-output"}:
        path = trial.path / "tracked.txt"
        argv[2] += {
            "redirection": f"\n: > '{path}'",
            "input": f"\n: < '{path}'",
            "overwritten-output": f"\n: > '{path}' > '{repo / 'elsewhere'}'",
            "auxiliary-output": f"\n: 3> '{path}'",
        }[reference]
    elif reference in {"nested-path", "nested-input", "nested-outside"}:
        path = trial.path / "tracked.txt"
        child = {
            "nested-path": f"cat '{path}'",
            "nested-input": f": < '{path}'",
            "nested-outside": f"cat '{repo / 'tracked.txt'}'",
        }[reference]
        argv[2] += f'\nbash -c "{child}"'
    elif reference in {"nested-after-redirect", "nested-in-if"}:
        child = f"cat '{trial.path / 'tracked.txt'}'"
        argv[2] += {
            "nested-after-redirect": f'\n< "{repo / "tracked.txt"}" bash -c "{child}"',
            "nested-in-if": f'\nif bash -c "{child}"; then :; fi',
        }[reference]
    elif reference == "unknown":
        argv[2] += '\ncat "$TARGET"'
    elif reference == "unparsable":
        argv[2] += '\ncat "unterminated'
    elif reference == "nested-unknown":
        argv[2] += '\nbash -c "$COMMAND"'
    observed = SimpleNamespace(
        pid=-41,
        info={"username": psutil.Process().username()},
        cwd=lambda: str(trial.path if reference == "cwd" else repo),
        cmdline=lambda: argv,
    )
    monkeypatch.setattr(worktree_usage, "_external_process_paths", scan_processes)
    iterations = 0

    def processes(_attrs):
        nonlocal iterations
        iterations += 1
        if recheck and iterations == 1:
            owner = SimpleNamespace(
                pid=os.getpid(),
                info=observed.info,
                cwd=lambda: str(repo),
                cmdline=lambda: [str(trial.path)],
            )
            return iter((owner,))
        return iter((observed,))

    monkeypatch.setattr(psutil, "process_iter", processes)

    result = trial_worktree.finish(trial.id)

    if recheck:
        assert iterations > 1
    if reference in {"outside", "nested-outside", "normal-argument", "unknown", "unparsable", "nested-unknown"}:
        assert result == trial_worktree.Result(trial.path, True)
        _assert_removed(repo, trial)
    else:
        assert not result.removed
        expected = "使用中: pid=-41" if reference == "cwd" else "資源を参照中: pid=-41"
        assert expected in result.reason
        for leaked in (str(repo), "x" * 20, "$TARGET", "$COMMAND", "unterminated", os.strerror(errno.ENAMETOOLONG), "閉じない"):
            assert leaked not in result.reason
        assert trial.path.is_dir()
        assert trial.ref is not None
        assert git_repository.git_output(repo, "rev-parse", trial.ref)


@pytest.mark.skipif(os.name != "posix", reason="固定文字列はPOSIXで観測した前置きで、引用符の要らないパスを前提にする")
def test_claude_bash_fixture_matches_prefix_writers(tmp_path):
    paths = {name: tmp_path / name for name in ("snapshot", "scripts", "data", "hooks", "root", "uv", "cache", "native")}
    values = dict.fromkeys(commit_hook_environment.CLAUDE_EXPORTS, "")
    values.update(
        zip(
            commit_hook_environment.CLAUDE_EXPORTS[:5],
            (str(paths[name]) for name in ("hooks", "root", "uv", "cache", "native")),
            strict=True,
        )
    )
    written = plugin_environment.claude_exports(str(paths["scripts"]), str(paths["data"]))
    written += commit_hook_environment.claude_exports(values)
    assert f"source {paths['snapshot']} 2>/dev/null || true && {written.lstrip()}" == _CLAUDE_BASH_HEAD.format(**paths)


@pytest.mark.skipif(os.name != "posix", reason="POSIXの長すぎるパス要素を実際に解決する")
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("unrelated", None),
        ("unrelated-heredoc", None),
        ("direct", "資源を参照中: pid=-42"),
        ("unknown", "shell"),
        ("prefix-path", "資源を参照中: pid=-42"),
        ("after-unresolvable", "資源を参照中: pid=-42"),
        ("starts-unresolvable", "資源を参照中: pid=-42"),
        ("starts-word", "資源を参照中: pid=-42"),
        ("starts-word-unrelated", None),
    ],
)
def test_trial_recovery_ignores_only_claude_bash_tool_prefix(repo, scan_processes, monkeypatch, command, expected):
    trial = trial_worktree.create(repo, _target(), branch=True)
    overlong = f"printf '%s\\n' {OVERLONG_WORD}"
    loop = repo.parent / "loop"
    loop.symlink_to(loop)
    after_loop = f"cat '{loop / 'x'}'; cat '{trial.path / 'tracked.txt'}' && {overlong}"
    user_command = {
        "after-unresolvable": after_loop,
        "starts-unresolvable": after_loop,
        "starts-word": after_loop,
        "starts-word-unrelated": f"cat '{loop / 'x'}'; {overlong}",
        "unrelated": f"{overlong} > '{repo / 'out.txt'}'",
        "unrelated-heredoc": f"cat > '{repo / 'out.txt'}' <<'EOF'\n{OVERLONG_WORD}\nEOF",
        "direct": f"cat '{trial.path / 'tracked.txt'}' && {overlong}",
        "unknown": f'cat "$TARGET" && {overlong}',
        "prefix-path": overlong,
    }[command]
    base = trial.path if command == "prefix-path" else repo.parent.resolve()
    body = _claude_bash_body(base, user_command, stdin=command != "unrelated-heredoc")
    if command == "starts-unresolvable":
        body = f"{loop}/x; {after_loop}"
    elif command.startswith("starts-word"):
        body = user_command
    assert_overlong_shell_body(body)
    observed = SimpleNamespace(
        pid=-42,
        info={"username": psutil.Process().username()},
        cwd=lambda: str(repo),
        cmdline=lambda: ["/bin/bash", "-c", body],
    )
    monkeypatch.setattr(worktree_usage, "_external_process_paths", scan_processes)
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter((observed,)))

    result = trial_worktree.finish(trial.id)

    if expected in (None, "shell"):
        assert result == trial_worktree.Result(trial.path, True)
        _assert_removed(repo, trial)
    else:
        assert not result.removed
        assert expected in result.reason
        assert trial.path.is_dir()


_PREPARE = "import pathlib,sys; (pathlib.Path(sys.argv[1])/'made.ignored').write_text(sys.argv[2]); sys.exit(int(sys.argv[3]))"


def test_explicit_discard_keeps_a_restorable_archive(repo, capsys):
    trial = trial_worktree.create(repo, _target(), branch=True)
    tracked = trial.path / "tracked.txt"
    tracked.write_text("コミット済み", encoding="utf-8")
    head = git_repository.commit_all(trial.path, "未統合のコミット")
    tracked.write_text("未コミット", encoding="utf-8")
    (trial.path / "new.txt").write_text("未追跡", encoding="utf-8")
    assert _run_cli("finish", trial.id, "--discard") == 0
    _assert_removed(repo, trial)
    archive = json.loads(capsys.readouterr().out)["archive"]
    assert "omitted" not in archive

    restored = _target("restored")
    command = shlex.split(archive["restore"].replace("<managed-temp内の未作成のパス>", shlex.quote(str(restored))))
    assert command[:2] == ["atk", "trial-worktree"]
    assert _run_cli(*command[2:], "--owner-pid", str(os.getpid())) == 0
    assert (restored / "tracked.txt").read_text(encoding="utf-8") == "未コミット"
    assert (restored / "new.txt").read_text(encoding="utf-8") == "未追跡"
    assert git_repository.git_output(restored, "rev-parse", "HEAD^") == head


@pytest.mark.parametrize("kind", ["clean", "ignored", "declared"])
def test_nothing_worth_keeping_leaves_no_archive(repo, kind):
    trial = trial_worktree.create(repo, _target(), branch=True, discard=kind == "declared")
    if kind == "ignored":
        (trial.path / "build.ignored").write_text("生成物", encoding="utf-8")
    elif kind == "declared":
        (trial.path / "tracked.txt").write_text("壊した差分", encoding="utf-8")
    result = trial_worktree.finish(trial.id, discard=kind != "declared")
    assert result.removed and result.archive is None
    assert not git_repository.git_output(repo, "for-each-ref", "refs/atk-trial-archive")


def test_explicit_discard_keeps_the_trial_when_the_archive_fails(repo, monkeypatch):
    trial = trial_worktree.create(repo, _target(), branch=True)
    (trial.path / "new.txt").write_text("未追跡", encoding="utf-8")
    invoke = trial_git.git

    def fail(path, *args, **kwargs):
        if args[0] == "commit-tree":
            raise OSError("disk full")
        return invoke(path, *args, **kwargs)

    monkeypatch.setattr(trial_git, "git", fail)
    result = trial_worktree.finish(trial.id, discard=True)
    assert not result.removed and "控えを保存できない" in result.reason
    assert (trial.path / "new.txt").read_text(encoding="utf-8") == "未追跡"


def _run_cli(*arguments: str) -> int:
    parser = argparse.ArgumentParser()
    trial_worktree.build_parser(parser)
    return trial_worktree.dispatch(parser.parse_args(arguments))


def _create_with_cli(repo: pathlib.Path, *options: str) -> int:
    return _run_cli("create", str(_target()), "--repo", str(repo), "--owner-pid", str(os.getpid()), *options)


def _commands_file(tmp_path: pathlib.Path, exit_code: int) -> str:
    file = tmp_path / "commands.json"
    argv = [sys.executable, "-c", _PREPARE, "{worktree}", "{lane}", str(exit_code)]
    file.write_text(json.dumps({"create": ["unused"], "prepare": argv}), encoding="utf-8")
    return str(file)


def test_create_runs_the_lane_prepare_procedure_and_finish_removes_its_output(repo, tmp_path, capsys):
    assert _create_with_cli(repo, "--commands-file", _commands_file(tmp_path, 0)) == 0
    output, error = capsys.readouterr()
    created = json.loads(output)
    assert (_target() / "made.ignored").read_text() == created["id"]
    assert created["prepare"]["child_exit_code"] == 0 and not error
    assert trial_worktree.finish(created["id"], discard=False, consumed=False, expected_path=None).removed


def test_failed_prepare_keeps_the_trial_for_discard(repo, tmp_path, capsys):
    assert _create_with_cli(repo, "--commands-file", _commands_file(tmp_path, 3)) == 1
    output, error = capsys.readouterr()
    assert not output and "prepare手順が終了3" in error
    trial_id = (_target() / "made.ignored").read_text()
    assert f"finish {trial_id} --discard" in error
    assert trial_worktree.finish(trial_id, discard=True, consumed=False, expected_path=None).removed


@pytest.mark.parametrize(
    ("file", "content", "reason"),
    [
        (None, "", None),
        (
            ".claude/settings.json",
            json.dumps({"hooks": {"WorktreeCreate": [{"hooks": [{"type": "command", "command": "true"}]}]}}),
            "WorktreeCreateフック",
        ),
        ("scripts/lane-commands.json", "{}", "scripts/lane-commands.json"),
    ],
)
def test_create_reports_preparation_only_when_the_project_defines_one(repo, capsys, file, content, reason):
    if file is not None:
        (repo / file).parent.mkdir()
        (repo / file).write_text(content, encoding="utf-8")
        git_repository.commit_all(repo, "準備を定める")
    assert _create_with_cli(repo) == 0
    output, error = capsys.readouterr()
    assert set(json.loads(output)) == {"id", "path", "ref"}
    if reason is None:
        assert not error
    else:
        assert reason in error and "--commands-file" in error


@pytest.mark.parametrize(("key", "accepted"), [("grep.patternType", True), ("core.worktree", False)])
def test_git_accepts_only_settings_that_keep_the_repository(repo, monkeypatch, key, accepted):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", key)
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "basic")
    if accepted:
        assert trial_git.git(repo, "rev-parse", "HEAD").returncode == 0
    else:
        with pytest.raises(ValueError, match="環境変数を解除"):
            trial_git.git(repo, "rev-parse", "HEAD")
