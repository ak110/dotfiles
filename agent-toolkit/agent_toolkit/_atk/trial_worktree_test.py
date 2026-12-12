import datetime
import errno
import json
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_activity, managed_temp, trial_worktree
from agent_toolkit._atk.managed_temp import paths, resources, sweep, trial_registry
from agent_toolkit._common import commit_hook_environment, plugin_environment, process_identity, session_activity
from agent_toolkit._git import worktrees
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_repository import leaf_git_commands  # noqa: F401  # pylint: disable=unused-import
from agent_toolkit._testing.trial_worktree_support import CLAUDE_BASH_HEAD as _CLAUDE_BASH_HEAD
from agent_toolkit._testing.trial_worktree_support import OVERLONG_WORD, assert_overlong_shell_body
from agent_toolkit._testing.trial_worktree_support import assert_removed as _assert_removed
from agent_toolkit._testing.trial_worktree_support import claude_bash_body as _claude_bash_body
from agent_toolkit._testing.trial_worktree_support import one_retry as _one_retry
from agent_toolkit._testing.trial_worktree_support import repo_fixture as repo_fixture
from agent_toolkit._testing.trial_worktree_support import retry as _retry
from agent_toolkit._testing.trial_worktree_support import scan_processes_fixture as scan_processes_fixture
from agent_toolkit._testing.trial_worktree_support import target as _target
from agent_toolkit._testing.trial_worktree_support import wait_gone as _wait_gone

pytestmark = [pytest.mark.windows, pytest.mark.usefixtures("leaf_git_commands")]


class _Interrupted(Exception):
    pass


def _interrupt_after(monkeypatch: pytest.MonkeyPatch, verb: str) -> None:
    invoke = trial_worktree._git  # pylint: disable=protected-access

    def interrupt_after(repo: pathlib.Path, *args: str, allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
        result = invoke(repo, *args, allowed=allowed)
        if args[:2] == ("worktree", verb):
            raise _Interrupted(verb)
        return result

    monkeypatch.setattr(trial_worktree, "_git", interrupt_after)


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
    invoke = trial_worktree._git  # pylint: disable=protected-access

    def interrupt_before_add(path, *args, **kwargs):
        if args[:2] == ("worktree", "add"):
            raise _Interrupted
        return invoke(path, *args, **kwargs)

    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as owner:
        try:
            identity = process_identity.ProcessIdentity.of(owner.pid)
            assert identity is not None
            with monkeypatch.context() as patch:
                patch.setattr(trial_worktree, "_git", interrupt_before_add)
                with pytest.raises(_Interrupted):
                    trial_worktree.create(repo, target, branch=True, hold=True, owner=identity)
        finally:
            owner.terminate()
    _wait_gone(identity)
    refs = git_repository.git_output(repo, "for-each-ref", "--format=%(refname)", "refs/heads/atk-trial/")
    assert refs and not target.exists()

    def observe(*, unresolved=None):
        if unknown:
            if unresolved is not None:
                unresolved.append((-1, lane_activity.Uncertainty.SHELL))
            return iter(())
        return iter([(target, "作成中のGit子プロセス")])

    with monkeypatch.context() as patch:
        patch.setattr(lane_activity, "_external_process_paths", observe)
        patch.setattr(session_activity, "host_process", lambda: None)
        patch.setattr(session_activity, "host_processes", lambda: ())
        result = _one_retry()
        assert not result.removed
        expected = f"参照しているか確認できないため、回収を保留した（pid=-1、{lane_activity.Uncertainty.SHELL.value}）"
        assert (expected if unknown else "Git子プロセス") in result.reason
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
        invoke = trial_worktree._git  # pylint: disable=protected-access

        def interrupt_before(path, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                raise _Interrupted
            return invoke(path, *args, **kwargs)

        patch.setattr(trial_worktree, "_git", interrupt_before)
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
        patch.setattr(lane_activity, "_external_process_paths", scan_processes)
        argv = [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)", str(trial.path)]
        with subprocess.Popen(argv, cwd=trial.path, stdout=subprocess.PIPE, text=True, encoding="utf-8") as reader:
            try:
                assert reader.stdout is not None and reader.stdout.readline().strip() == "ready"
                process = psutil.Process(reader.pid)
                observed = SimpleNamespace(
                    pid=reader.pid, info=process.as_dict(attrs=["username"]), cwd=process.cwd, cmdline=process.cmdline
                )
                patch.setattr(psutil, "process_iter", lambda _attrs: iter((observed,)))
                reason = _retry()[0].reason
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
    monkeypatch.setattr(lane_activity, "_external_process_paths", scan_processes)
    assert trial_worktree.finish(trial.id) == trial_worktree.Result(trial.path, True)


@pytest.mark.skipif(os.name != "posix", reason="POSIXの長すぎるパス要素を実際に解決する")
@pytest.mark.parametrize(
    ("reference", "recheck"),
    [
        ("outside", False),
        ("inside", False),
        ("other-argument", False),
        ("normal-argument", False),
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
    monkeypatch.setattr(lane_activity, "_external_process_paths", scan_processes)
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
    if reference in {"outside", "nested-outside"}:
        assert result == trial_worktree.Result(trial.path, True)
        _assert_removed(repo, trial)
    else:
        assert not result.removed
        shell = f"確認できないため、回収を保留した（pid=-41、{lane_activity.Uncertainty.SHELL.value}）"
        expected = {
            "normal-argument": f"確認できないため、回収を保留した（pid=-41、{lane_activity.Uncertainty.PATH.value}）",
            "unknown": shell,
            "unparsable": shell,
            "nested-unknown": shell,
            "cwd": "使用中: pid=-41",
        }.get(reference, "資源を参照中: pid=-41")
        assert expected in result.reason
        for leaked in (str(repo), "x" * 20, "$TARGET", "$COMMAND", "unterminated", os.strerror(errno.ENAMETOOLONG), "閉じない"):
            assert leaked not in result.reason
        assert trial.path.is_dir()
        assert trial.ref is not None
        assert git_repository.git_output(repo, "rev-parse", trial.ref)


@pytest.mark.skipif(os.name != "posix", reason="固定文字列はPOSIXで観測した前置きで、引用符の要らないパスを前提にする")
def test_claude_bash_fixture_matches_prefix_writers(tmp_path):
    """観測した前置きの固定文字列が、前置きを作る側の現在の出力と一致する。  pyfltr: allow-comment"""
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
    ],
)
def test_trial_recovery_ignores_only_claude_bash_tool_prefix(repo, scan_processes, monkeypatch, command, expected):
    """Bashツールの前置きは参照先の判定に数えず、後ろのコマンドの参照と判定不能は保つ。  pyfltr: allow-comment"""
    trial = trial_worktree.create(repo, _target(), branch=True)
    overlong = f"printf '%s\\n' {OVERLONG_WORD}"
    user_command = {
        "unrelated": f"{overlong} > '{repo / 'out.txt'}'",
        "unrelated-heredoc": f"cat > '{repo / 'out.txt'}' <<'EOF'\n{OVERLONG_WORD}\nEOF",
        "direct": f"cat '{trial.path / 'tracked.txt'}' && {overlong}",
        "unknown": f'cat "$TARGET" && {overlong}',
        "prefix-path": overlong,
    }[command]
    base = trial.path if command == "prefix-path" else repo.parent.resolve()
    body = _claude_bash_body(base, user_command, stdin=command != "unrelated-heredoc")
    assert_overlong_shell_body(body)
    observed = SimpleNamespace(
        pid=-42,
        info={"username": psutil.Process().username()},
        cwd=lambda: str(repo),
        cmdline=lambda: ["/bin/bash", "-c", body],
    )
    monkeypatch.setattr(lane_activity, "_external_process_paths", scan_processes)
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter((observed,)))

    result = trial_worktree.finish(trial.id)

    if expected is None:
        assert result == trial_worktree.Result(trial.path, True)
        _assert_removed(repo, trial)
    else:
        if expected == "shell":
            expected = f"確認できないため、回収を保留した（pid=-42、{lane_activity.Uncertainty.SHELL.value}）"
        assert not result.removed
        assert expected in result.reason
        assert trial.path.is_dir()


@pytest.mark.parametrize("source", ["cwd", "argv"])
def test_recovery_uses_process_paths_without_resolving_them_again(repo, scan_processes, monkeypatch, source):
    trial = trial_worktree.create(repo, _target())
    unrelated = repo.parent.resolve()
    external_argument = unrelated / "external-argument"
    external_target = unrelated / "observed-path"
    tracked_file = trial.path / "tracked.txt"
    if os.name == "nt":
        pipes = [
            pathlib.Path(r"\\.\PIPE\gecko-crash"),
            pathlib.Path(r"\\?\pipe\gecko-crash"),
            pathlib.Path(r"\\server\PiPe\remote"),
            pathlib.Path(r"\\?\UNC\server\pipe\remote"),
        ]
        file_argument = pathlib.Path(r"\\server\share\pipe\tracked.txt")
    else:
        pipes = []
        file_argument = tracked_file
    realpath = os.path.realpath

    def resolve_path(value, *args, **kwargs):
        path = pathlib.Path(value)
        if path in pipes:
            pytest.fail("名前付きパイプをファイルとして開かない")
        if path == external_target:
            raise OSError(231, "All pipe instances are busy", str(path))
        if path == external_argument:
            return str(external_target)
        if file_argument != tracked_file and path == file_argument:
            return str(tracked_file)
        return realpath(value, *args, **kwargs)

    username = lane_activity.psutil.Process().username()

    class Process:
        info = {"username": username}

        def __init__(self, pid, cwd, argv):
            self.pid = pid
            self._cwd = cwd
            self._argv = argv

        def cwd(self):
            return str(self._cwd)

        def cmdline(self):
            return self._argv

    own = Process(os.getpid(), unrelated, [*map(str, pipes), str(external_argument), str(trial.path)])
    holder = Process(-1, trial.path if source == "cwd" else unrelated, [str(file_argument)] if source == "argv" else [])
    processes = [own, holder]
    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", resolve_path)
        patch.setattr(lane_activity.psutil, "process_iter", lambda *_args, **_kwargs: processes)
        patch.setattr(lane_activity, "_external_process_paths", scan_processes)
        held = trial_worktree.finish(trial.id)
        assert not held.removed and held.reason.endswith("pid=-1")
        assert trial.path.is_dir()
    assert _one_retry() == trial_worktree.Result(trial.path, True)


@pytest.mark.parametrize("observation", ["initial", "unresolved", "gone", "outside", "inside"])
def test_trial_recovery_uses_latest_external_reference(repo, scan_processes, monkeypatch, observation):
    trial = trial_worktree.create(repo, _target(), branch=True)
    assert trial.ref is not None
    alias = repo / "uncertain"
    module, attribute = (os.path, "_getfinalpathname") if os.name == "nt" else (os, "lstat")
    original = getattr(module, attribute)

    def resolve_component(value, *args, **kwargs):
        if pathlib.Path(os.fsdecode(value).removeprefix("\\\\?\\")) in {alias, alias / "tracked.txt"}:
            if os.name == "nt":
                raise PermissionError(13, "参照先を読み取れない", value, 5)
            raise PermissionError(13, "参照先を読み取れない", value)
        return original(value, *args, **kwargs)

    username = lane_activity.psutil.Process().username()

    class Process:
        info = {"username": username}

        def __init__(self, pid, argument):
            self.pid = pid
            self.argument = argument

        def cwd(self):
            return str(repo)

        def cmdline(self):
            return [str(self.argument)]

    own = Process(os.getpid(), trial.path)
    uncertain = Process(-1, alias / "tracked.txt")
    outside = Process(-1, repo / "missing.txt")
    inside = Process(-1, trial.path / "tracked.txt")
    iterations = 0

    def processes(*_args, **_kwargs):
        nonlocal iterations
        iterations += 1
        if observation == "initial":
            return [uncertain]
        if iterations == 1:
            return [own, uncertain]
        return {"unresolved": [uncertain], "gone": [], "outside": [outside], "inside": [inside]}[observation]

    with monkeypatch.context() as patch:
        patch.setattr(module, attribute, resolve_component)
        patch.setattr(lane_activity.psutil, "process_iter", processes)
        patch.setattr(lane_activity, "_external_process_paths", scan_processes)
        # 模擬プロセス表には祖先がなく、別の実機表から自己参照を補わない。  # pyfltr: allow-comment
        patch.setattr(process_identity, "parents", lambda _process: [])
        outcome = trial_worktree.finish(trial.id)
        if observation in {"gone", "outside"}:
            assert iterations == 3
            assert outcome.removed
            _assert_removed(repo, trial)
            return
        assert iterations == (1 if observation == "initial" else 2)
        assert not outcome.removed
        if observation == "inside":
            assert "参照中: pid=-1" in outcome.reason
        else:
            assert f"確認できないため、回収を保留した（pid=-1、{lane_activity.Uncertainty.PATH.value}）" in outcome.reason
            assert "同じ回収操作を再実行" in outcome.reason
            assert "読み取れない" not in outcome.reason and str(alias) not in outcome.reason
        assert trial.path.is_dir()
        assert git_repository.git_output(repo, "rev-parse", trial.ref)
    assert _one_retry() == trial_worktree.Result(trial.path, True)


def test_explicit_hold_survives_owner_exit(repo):
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as owner:
        try:
            identity = process_identity.ProcessIdentity.of(owner.pid)
            assert identity is not None
            trial = trial_worktree.create(repo, _target(), hold=True, owner=identity)
            assert "所有" in trial_worktree.finish(trial.id, consumed=True).reason
        finally:
            owner.terminate()
    _wait_gone(identity)
    assert "消費完了" in _retry()[0].reason
    assert trial_worktree.finish(trial.id, consumed=True).removed
    _assert_removed(repo, trial)


def test_mismatched_expected_path_does_not_release_either_trial(repo):
    first = trial_worktree.create(repo, _target("first"), hold=True)
    second = trial_worktree.create(repo, _target("second"), hold=True)
    rejected = trial_worktree.finish(first.id, expected_path=second.path, consumed=True, discard=True)
    assert not rejected.removed and "期待した試行パス" in rejected.reason
    assert first.path.is_dir() and second.path.is_dir()
    assert not trial_worktree.finish(first.id, expected_path=first.path).removed
    assert trial_worktree.finish(first.id, expected_path=first.path, consumed=True).removed
    assert second.path.is_dir()


def test_ignored_outputs_are_discarded_but_untracked_needs_explicit_discard(repo):
    trial = trial_worktree.create(repo, _target(), branch=True)
    (trial.path / "build.ignored").write_text("生成物", encoding="utf-8")
    (trial.path / "cache").mkdir()
    (trial.path / "cache" / "nested.ignored").write_text("生成物", encoding="utf-8")
    assert trial_worktree.finish(trial.id).removed
    _assert_removed(repo, trial)

    kept = trial_worktree.create(repo, _target("kept"))
    (kept.path / "note.txt").write_text("試験の入力", encoding="utf-8")
    (kept.path / "empty").mkdir()
    assert not trial_worktree.finish(kept.id).removed
    assert (kept.path / "note.txt").is_file()
    assert not _one_retry().removed
    assert trial_worktree.finish(kept.id, discard=True).removed
    _assert_removed(repo, kept)


def test_discard_declared_at_creation_lets_retry_remove_changes_after_owner_exit(repo):
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity is not None
        declared = trial_worktree.create(repo, _target("declared"), branch=True, owner=identity, discard=True)
        undeclared = trial_worktree.create(repo, _target("undeclared"), owner=identity)
        for trial in (declared, undeclared):
            (trial.path / "note.txt").write_text("試験の出力", encoding="utf-8")
        owner.communicate(timeout=10)
    _wait_gone(identity)
    results = {result.path: result for result in _retry()}
    assert results[declared.path].removed
    _assert_removed(repo, declared)
    assert not results[undeclared.path].removed
    assert (undeclared.path / "note.txt").is_file()


def test_held_group_trial_keeps_unintegrated_work_after_owner_exit_until_consumed(repo):
    """レーン内の群は消費完了まで保持し、作成者の終了後も後任が統合してから退避なしで回収できる。  pyfltr: allow-comment"""
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity is not None
        group = trial_worktree.create(repo, _target("group"), branch=True, owner=identity, hold=True)
        assert group.ref is not None
        (group.path / "tracked.txt").write_text("群の成果\n", encoding="utf-8")
        produced = git_repository.commit_all(group.path, "群の成果")
        owner.communicate(timeout=10)
    _wait_gone(identity)
    assert not _one_retry().removed
    assert git_repository.git_output(repo, "rev-parse", group.ref) == produced
    assert not trial_worktree.finish(group.id, discard=True, expected_path=group.path).removed
    git_repository.run_git(repo, "merge", "--ff-only", group.ref)
    assert trial_worktree.finish(group.id, discard=True, consumed=True, expected_path=group.path).removed
    _assert_removed(repo, group)
    assert git_repository.git_output(repo, "rev-parse", "main") == produced
    assert git_repository.git_output(repo, "stash", "list") == ""


def test_sweep_retries_finished_trials_and_keeps_held_and_unrelated_worktrees(repo, monkeypatch):
    now = datetime.datetime.now(datetime.UTC)
    monkeypatch.setattr(resources, "process_references", lambda: [])
    lane = repo.parent / "lane-body"
    git_repository.run_git(repo, "worktree", "add", "-b", "lane-branch", str(lane))
    (lane / "tracked.txt").write_text("レーン本体の未統合の変更\n", encoding="utf-8")
    lane_commit = git_repository.commit_all(lane, "レーン本体の未統合コミット")
    main_head = git_repository.git_output(repo, "rev-parse", "main")
    area = managed_temp.resolve_session_temp("trial-owner")
    owners = []
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity is not None
        finished = trial_worktree.create(repo, area / "finished", branch=True, owner=identity)
        (finished.path / "build.ignored").write_text("生成物", encoding="utf-8")
        held = trial_worktree.create(repo, area / "held", owner=identity, hold=True)
        owners.append(identity)
        owner.communicate(timeout=10)
    _wait_gone(identity)
    (area / sweep.OWNER_FILE).write_text(str(owners[0].pid), encoding="ascii")

    def age() -> None:
        stamp = (now - datetime.timedelta(days=3)).timestamp()
        for item in [*area.rglob("*"), area]:
            if os.utime in os.supports_follow_symlinks:
                os.utime(item, (stamp, stamp), follow_symlinks=False)
            elif not item.is_symlink():
                os.utime(item, (stamp, stamp))

    age()
    result = managed_temp.sweep_managed_temp(now=now, force=True, retry_trials=trial_worktree.retry_for_sweep)

    assert not result.failed
    assert finished.path in result.deleted and held.path not in result.deleted
    _assert_removed(repo, finished)
    assert held.path.is_dir()
    age()
    assert not managed_temp.sweep_managed_temp(now=now, force=True, retry_trials=trial_worktree.retry_for_sweep).deleted
    assert held.path.is_dir()
    assert trial_worktree.finish(held.id, consumed=True, expected_path=held.path).removed
    _assert_removed(repo, held)
    assert git_repository.git_output(repo, "rev-parse", "main") == main_head
    assert git_repository.git_output(repo, "rev-parse", "lane-branch") == lane_commit
    assert sorted(entry.path for entry in worktrees.list_worktrees(repo)) == sorted([repo, lane])
    assert not _retry()


def test_cli_creates_and_finishes_trial_owned_by_given_process(repo, capsys):
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity is not None
        target = _target("cli")
        with pytest.raises(SystemExit, match="0"):
            atk.main(["trial-worktree", "create", str(target), "--repo", str(repo), "--owner-pid", str(owner.pid)])
        created = json.loads(capsys.readouterr().out)
        assert created["path"] == str(target) and created["ref"] is None
        assert git_repository.git_output(target, "rev-parse", "HEAD") == git_repository.git_output(repo, "rev-parse", "main")
        with pytest.raises(SystemExit) as rejected:
            atk.main(["trial-worktree", "finish", created["id"], "--expected-path", str(target)])
        assert rejected.value.code == 1
        captured = capsys.readouterr()
        result = json.loads(captured.out)
        assert captured.err == "" and result["path"] == str(target) and result["removed"] is False
        assert "所有プロセス" in result["reason"]
        owner.communicate(timeout=10)
    _wait_gone(identity)
    with pytest.raises(SystemExit) as finished:
        atk.main(["trial-worktree", "finish", created["id"], "--expected-path", str(target)])
    assert finished.value.code == 0
    assert json.loads(capsys.readouterr().out)["removed"]
    assert not target.exists()


@pytest.mark.skipif(os.name == "nt", reason="シンボリックリンクの作成に権限が要る")
def test_discard_removes_dependency_links_without_touching_their_targets(repo, tmp_path):
    dependencies = tmp_path / "target-venv"
    dependencies.mkdir()
    (dependencies / "installed.txt").write_text("対象worktreeの依存", encoding="utf-8")
    trial = trial_worktree.create(repo, _target())
    (trial.path / ".venv").symlink_to(dependencies, target_is_directory=True)
    assert trial_worktree.finish(trial.id, discard=True).removed
    _assert_removed(repo, trial)
    assert (dependencies / "installed.txt").read_text(encoding="utf-8") == "対象worktreeの依存"


def test_sweep_without_trial_retry_keeps_registered_trials(repo):
    trial = trial_worktree.create(repo, _target())
    result = managed_temp.sweep_managed_temp(now=datetime.datetime.now(datetime.UTC), force=True)
    assert not result.failed and trial.path not in result.deleted
    assert trial.path.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIXのシェルから起動する")
def test_cli_finish_ignores_its_own_launcher_arguments_and_unrelated_rebase_marks(repo):
    other = _target("other")
    git_repository.run_git(repo, "worktree", "add", "--detach", str(other))
    other_admin = pathlib.Path(git_repository.git_output(other, "rev-parse", "--absolute-git-dir"))
    (other_admin / "REBASE_HEAD").write_text(git_repository.git_output(repo, "rev-parse", "main") + "\n", encoding="ascii")
    trial = trial_worktree.create(repo, _target("launched"), branch=True)
    # 子の走査は自身と起動元のshだけを見て、共用ホストの無関係なプロセスに合否を左右されない。  # pyfltr: allow-comment
    runner = (
        "import os, pathlib, sys\n"
        "import psutil\n"
        "owned = {os.getpid(), os.getppid()}\n"
        "every = psutil.process_iter\n"
        "psutil.process_iter = lambda *a, **k: (p for p in every(*a, **k) if p.pid in owned)\n"
        "from agent_toolkit._atk.managed_temp import paths\n"
        "paths._temp_root_path = lambda: pathlib.Path(sys.argv[1])\n"
        "paths._state_root_path = lambda: pathlib.Path(sys.argv[2])\n"
        "from agent_toolkit import atk\n"
        "atk.main(sys.argv[3:])\n"
    )
    script = paths.temp_root() / "finish-runner.py"
    script.write_text(runner, encoding="utf-8")
    arguments = [str(paths.temp_root()), str(paths.state_root()), "trial-worktree", "finish", trial.id]
    launcher = ["sh", "-c", '"$@"; exit $?', "sh", sys.executable, str(script), *arguments, "--expected-path", str(trial.path)]
    finished = subprocess.run(launcher, check=False, capture_output=True, text=True, encoding="utf-8")
    assert finished.returncode == 0, finished.stdout + finished.stderr
    _assert_removed(repo, trial)
    assert other.is_dir()


@pytest.mark.parametrize(
    ("parameters", "accepted"),
    [
        pytest.param(None, True, id="hooks-path-only"),
        pytest.param("{hooks} {hooks}", True, id="hooks-path-repeated"),
        pytest.param("'CORE.HOOKSPATH'='/x'", True, id="case-insensitive-key"),
        pytest.param("{hooks} 'core.worktree'='/x'", False, id="with-other-key"),
        pytest.param("'safe.directory'='*'", False, id="other-key-only"),
        pytest.param("'core.hooksPath'", False, id="without-value"),
        pytest.param("'core.hooksPath'='/x", False, id="unparsable"),
    ],
)
def test_git_config_parameters_allow_only_hooks_path(repo, monkeypatch, tmp_path, parameters, accepted):
    hooks = commit_hook_environment.config_parameter(tmp_path / "hook's dir!")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", hooks if parameters is None else parameters.format(hooks=hooks))
    if not accepted:
        with pytest.raises(ValueError, match="Gitのリポジトリ選択を上書きする環境変数"):
            trial_worktree.create(repo, _target())
        assert not os.path.lexists(_target())
        return
    trial = trial_worktree.create(repo, _target())
    assert trial_worktree.finish(trial.id).removed
    _assert_removed(repo, trial)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["create", "relative"], "pathは絶対パスで指定する: relative"),
        (["finish", "invalid"], "試行IDが不正"),
    ],
)
def test_cli_exception_has_only_diagnostic(arguments, message, capsys):
    if arguments[0] == "create":
        arguments = [*arguments, "--owner-pid", str(os.getpid())]
    with pytest.raises(SystemExit, match="1"):
        atk.main(["trial-worktree", *arguments])
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == message + "\n"


@pytest.mark.parametrize("changed", [None, "file", "empty"])
def test_consumed_trial_rechecks_disposal_after_git_unlock(repo, changed):
    trial = trial_worktree.create(repo, _target(), branch=True, hold=True)
    (trial.path / "tracked.txt").write_text("試行", encoding="utf-8")
    git_repository.commit_all(trial.path, "合成")
    note = trial.path / "note"
    note.write_text("処分してよい", encoding="utf-8")
    git_repository.run_git(repo, "worktree", "lock", str(trial.path))
    result = trial_worktree.finish(trial.id, consumed=True, discard=True, expected_path=trial.path)
    assert not result.removed and "ロック" in result.reason
    if changed == "empty":
        (trial.path / "later").mkdir()
    elif changed:
        note.write_text("後から書いた", encoding="utf-8")
    git_repository.run_git(repo, "worktree", "unlock", str(trial.path))
    result = _one_retry()
    if changed:
        assert not result.removed and "変化" in result.reason
        assert (trial.path / "later").is_dir() if changed == "empty" else note.read_text(encoding="utf-8") == "後から書いた"
    else:
        assert result.removed
        _assert_removed(repo, trial)


@pytest.mark.parametrize("remaining", ["none", "ref", "replacement"])
def test_orphaned_ready_registration_never_deletes_other_resources(repo, remaining):
    trial = trial_worktree.create(repo, _target(), branch=True)
    assert trial.ref
    git_repository.run_git(repo, "worktree", "remove", str(trial.path))
    if remaining != "ref":
        git_repository.run_git(repo, "update-ref", "-d", trial.ref)
    if remaining == "replacement":
        trial.path.mkdir()
    result = trial_worktree.finish(trial.id)
    assert result.removed == (remaining == "none")
    assert trial.path.exists() == (remaining == "replacement")
    assert bool(trial_registry.files(paths.state_root())) == (remaining != "none")
    assert bool(git_repository.git_output(repo, "for-each-ref", trial.ref)) == (remaining == "ref")


def test_sweep_retention_diagnostics_replace_previous_results(repo, monkeypatch):
    now = datetime.datetime.now(datetime.UTC)
    monkeypatch.setattr(resources, "process_references", lambda: [])
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity
        held = trial_worktree.create(repo, _target("held"), owner=identity, hold=True)
        finished = trial_worktree.create(repo, _target("done"), owner=identity)
        owner.communicate(timeout=10)
    _wait_gone(identity)
    report = paths.state_root() / ".sweep" / "last-trial-sweep.json"
    result = sweep.sweep_managed_temp(now=now, force=True, retry_trials=trial_worktree.retry_for_sweep)
    assert finished.path in result.deleted
    first = json.loads(report.read_text(encoding="utf-8"))
    assert first["retained"] == {held.id: "試行の消費完了が明示されていない"}
    assert datetime.datetime.fromisoformat(first["at"]).tzinfo
    assert trial_worktree.finish(held.id, consumed=True).removed
    sweep.sweep_managed_temp(now=now, force=True, retry_trials=trial_worktree.retry_for_sweep)
    assert json.loads(report.read_text(encoding="utf-8"))["retained"] == {}
