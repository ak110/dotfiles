import datetime
import io
import json
import os
import pathlib
import subprocess
import sys
import types

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import managed_temp, trial_git, trial_worktree, worktree_usage
from agent_toolkit._atk.managed_temp import paths, resources, sweep, sweep_lock, trial_registry
from agent_toolkit._common import commit_hook_environment, process_identity
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import worktrees
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.trial_worktree_support import SUBMODULE as _SUBMODULE
from agent_toolkit._testing.trial_worktree_support import add_submodule_fixture as add_submodule_fixture
from agent_toolkit._testing.trial_worktree_support import assert_removed as _assert_removed
from agent_toolkit._testing.trial_worktree_support import one_retry as _one_retry
from agent_toolkit._testing.trial_worktree_support import repo_fixture as repo_fixture
from agent_toolkit._testing.trial_worktree_support import retry as _retry
from agent_toolkit._testing.trial_worktree_support import scan_processes_fixture as scan_processes_fixture
from agent_toolkit._testing.trial_worktree_support import target as _target
from agent_toolkit._testing.trial_worktree_support import template_fixture as template_fixture
from agent_toolkit._testing.trial_worktree_support import wait_gone as _wait_gone

pytestmark = [pytest.mark.windows, pytest.mark.usefixtures("leaf_git_commands")]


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

    username = worktree_usage.psutil.Process().username()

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
        patch.setattr(worktree_usage.psutil, "process_iter", lambda *_args, **_kwargs: processes)
        patch.setattr(worktree_usage, "_external_process_paths", scan_processes)
        held = trial_worktree.finish(trial.id)
        assert not held.removed and held.reason.endswith(f"pid=-1\n{Check.DATA}")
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

    username = worktree_usage.psutil.Process().username()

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
        patch.setattr(worktree_usage.psutil, "process_iter", processes)
        patch.setattr(worktree_usage, "_external_process_paths", scan_processes)
        patch.setattr(process_identity, "parents", lambda _process: [])
        outcome = trial_worktree.finish(trial.id)
        if observation != "inside":
            assert outcome.removed
            _assert_removed(repo, trial)
            return
        assert iterations == 2
        assert not outcome.removed
        assert "参照中: pid=-1" in outcome.reason
        assert trial.path.is_dir()
        assert git_repository.git_output(repo, "rev-parse", trial.ref)
    assert _one_retry() == trial_worktree.Result(trial.path, True)


def test_explicit_hold_survives_owner_exit(repo):
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as owner:
        try:
            identity = process_identity.ProcessIdentity.of(owner.pid)
            assert identity is not None
            trial = trial_worktree.create(repo, _target(), hold=True, owner=identity)
            (trial.path / "uncommitted.txt").write_text("未保存の成果", encoding="utf-8")
            assert "所有" in trial_worktree.finish(trial.id, consumed=True, discard=True).reason
        finally:
            owner.terminate()
    _wait_gone(identity)
    assert "消費完了" in _retry()[0].reason
    assert trial_worktree.finish(trial.id, consumed=True, discard=True).removed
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
        owner.communicate()
    _wait_gone(identity)
    results = {result.path: result for result in _retry()}
    assert results[declared.path].removed
    _assert_removed(repo, declared)
    assert not results[undeclared.path].removed
    assert (undeclared.path / "note.txt").is_file()


def test_held_group_trial_keeps_unintegrated_work_after_owner_exit_until_consumed(repo):
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity is not None
        group = trial_worktree.create(repo, _target("group"), branch=True, owner=identity, hold=True)
        assert group.ref is not None
        (group.path / "tracked.txt").write_text("群の成果\n", encoding="utf-8")
        produced = git_repository.commit_all(group.path, "群の成果")
        owner.communicate()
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
        (held.path / "uncommitted.txt").write_text("未統合の変更", encoding="utf-8")
        owners.append(identity)
        owner.communicate()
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
    assert trial_worktree.finish(held.id, consumed=True, discard=True, expected_path=held.path).removed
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
        owner.communicate()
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
    assert captured.out == "" and captured.err.startswith(message)
    if arguments[0] == "finish":
        assert "32桁の16進ID" in captured.err
        assert "git worktree list" in captured.err
        assert ".sweep" in captured.err and "trial-worktrees" in captured.err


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
        (held.path / "uncommitted.txt").write_text("未保存", encoding="utf-8")
        finished = trial_worktree.create(repo, _target("done"), owner=identity)
        owner.communicate()
    _wait_gone(identity)
    report = paths.state_root() / ".sweep" / "last-trial-sweep.json"
    result = sweep.sweep_managed_temp(now=now, force=True, retry_trials=trial_worktree.retry_for_sweep)
    assert finished.path in result.deleted
    first = json.loads(report.read_text(encoding="utf-8"))
    assert first["retained"] == {held.id: Check.MISTAKE.explain("試行の消費完了が明示されていない")}
    assert datetime.datetime.fromisoformat(first["at"]).tzinfo
    assert trial_worktree.finish(held.id, consumed=True, discard=True).removed
    sweep.sweep_managed_temp(now=now, force=True, retry_trials=trial_worktree.retry_for_sweep)
    assert json.loads(report.read_text(encoding="utf-8"))["retained"] == {}


def test_finish_accepts_registered_trial_path_and_rejects_mismatched_expected_path(repo, capsys):
    trial = trial_worktree.create(repo, _target("by-path"), branch=True)
    other = _target("other")
    mismatch = trial_worktree.finish(str(trial.path), expected_path=other)
    assert not mismatch.removed and "期待した試行パスと異なる" in mismatch.reason
    assert trial.path.is_dir()

    with pytest.raises(SystemExit, match="0"):
        atk.main(["trial-worktree", "finish", str(trial.path), "--expected-path", str(trial.path)])
    payload = json.loads(capsys.readouterr().out)
    assert payload["removed"] is True and payload["path"] == str(trial.path)
    _assert_removed(repo, trial)

    with pytest.raises(SystemExit, match="1"):
        atk.main(["trial-worktree", "finish", str(other)])
    err = capsys.readouterr().err
    assert "32桁の16進ID" in err and "git worktree list" in err and "trial-worktrees" in err


@pytest.mark.skipif(os.name != "posix", reason="POSIXのENAMETOOLONGを実パス解決で再現する")
@pytest.mark.parametrize("mentions_trial", [False, True])
def test_finish_handles_overlong_non_shell_process_argument(repo, scan_processes, monkeypatch, mentions_trial):
    trial = trial_worktree.create(repo, _target("overlong-arg"), branch=True)
    padding = "x" * 5000
    payload = (
        f'{{"DBUS_SESSION_BUS_ADDRESS":"unix:path={repo.parent / "bus"}",'
        f'"TARGET":"{trial.path / "tracked.txt"}","PAD":"{padding}"}}'
        if mentions_trial
        else f'{{"DBUS_SESSION_BUS_ADDRESS":"unix:path={repo.parent / "bus"}","PAD":"{padding}"}}'
    )
    username = worktree_usage.psutil.Process().username()

    class Process:
        pid = -99
        info = {"username": username}

        def cwd(self):
            return str(repo)

        def cmdline(self):
            return [sys.executable, "worker.py", payload]

    with monkeypatch.context() as patch:
        patch.setattr(worktree_usage.psutil, "process_iter", lambda *_args, **_kwargs: iter((Process(),)))
        patch.setattr(worktree_usage, "_external_process_paths", scan_processes)
        result = trial_worktree.finish(trial.id)

    if mentions_trial:
        assert not result.removed and "資源を参照中: pid=-99" in result.reason
        assert trial.path.is_dir()
    else:
        assert result.removed
        _assert_removed(repo, trial)


@pytest.mark.parametrize("location", [".venv", "deps/sub/.venv"])
def test_finish_cost_does_not_grow_with_ignored_files(repo, add_submodule, monkeypatch, location):
    add_submodule("deps/sub")
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    git_repository.commit_all(repo, "ignore venv")
    opened: list[pathlib.Path] = []
    launched: list[list[str]] = []
    launch = git_command._launch

    def recording_open(original):
        def record(file, *args, **kwargs):
            if isinstance(file, str | os.PathLike):
                opened.append(pathlib.Path(file))
            return original(file, *args, **kwargs)

        return record

    def recording_launch(command, **kwargs):
        launched.append(command)
        return launch(command, **kwargs)

    def finish(count: int) -> int:
        trial = trial_worktree.create(repo, _target(f"ignored-{count}"), branch=True)
        git_repository.run_git(trial.path, *_SUBMODULE, "update", "--init", "deps/sub")
        sub = trial.path / "deps" / "sub"
        exclude = pathlib.Path(git_repository.git_output(sub, "rev-parse", "--absolute-git-dir")) / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text(".venv/\n", encoding="utf-8")
        package = trial.path / location / "package"
        package.mkdir(parents=True)
        for index in range(count):
            (package / f"module{index}.py").write_text("x = 1\n", encoding="utf-8")
        opened.clear()
        launched.clear()
        with monkeypatch.context() as patch:
            patch.setattr(io, "open", recording_open(io.open))
            patch.setattr(os, "open", recording_open(os.open))
            patch.setattr(git_command, "_launch", recording_launch)
            result = trial_worktree.finish(trial.id)
        assert result.removed, result.reason
        _assert_removed(repo, trial)
        assert trial.path / "tracked.txt" in opened
        assert not [file for file in opened if file.is_relative_to(package) and file.suffix == ".py"]
        return len(launched)

    assert finish(1) == finish(20)


@pytest.mark.parametrize("mode", ["uninitialized", "clean", "dirty"])
def test_finish_handles_submodule_trial_worktree(repo, add_submodule, mode, monkeypatch):
    add_submodule("deps/sub")

    trial = trial_worktree.create(repo, _target(f"sub-{mode}"), branch=True)
    if mode in {"clean", "dirty"}:
        git_repository.run_git(trial.path, *_SUBMODULE, "update", "--init", "deps/sub")
    if mode == "dirty":
        (trial.path / "deps" / "sub" / "sub.txt").write_text("modified\n", encoding="utf-8")
        retained = trial_worktree.finish(trial.id)
        assert not retained.removed and "初期OIDからの変更" in retained.reason
        later = trial_worktree.time.time() + 8 * 86400
        monkeypatch.setattr(trial_worktree.time, "time", lambda: later)
        held = _one_retry()
        assert not held.removed and "サブモジュール" in held.reason
        assert trial.path.is_dir()

    removed = trial_worktree.finish(trial.id, discard=True)
    assert removed.removed
    assert ("omitted" in (removed.archive or {})) is (mode == "dirty")
    _assert_removed(repo, trial)


@pytest.mark.parametrize("hold", [True, False])
def test_sweep_auto_recovers_clean_integrated_trial_after_owner_exit(repo, monkeypatch, hold):
    monkeypatch.setattr(resources, "process_references", lambda: [])
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity is not None
        trial = trial_worktree.create(repo, _target(f"integrated-{hold}"), branch=True, hold=hold, owner=identity)
        assert trial.ref is not None
        (trial.path / "tracked.txt").write_text(f"統合済み成果-{hold}\n", encoding="utf-8")
        git_repository.commit_all(trial.path, "統合される成果")
        git_repository.run_git(repo, "merge", "--ff-only", trial.ref)
        owner.communicate()
    _wait_gone(identity)

    now = datetime.datetime.now(datetime.UTC)
    managed_temp.sweep_managed_temp(now=now, force=True)
    assert trial.path.exists()
    result = managed_temp.sweep_managed_temp(now=now, retry_trials=trial_worktree.retry_for_sweep)
    assert trial.path in result.deleted
    _assert_removed(repo, trial)


@pytest.mark.parametrize("obstacle", ["unintegrated_commit", "dirty_tracked", "untracked_file", "owner_alive"])
def test_sweep_retains_unintegrated_dirty_or_active_trial(repo, monkeypatch, obstacle):
    monkeypatch.setattr(resources, "process_references", lambda: [])
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity is not None
        trial = trial_worktree.create(repo, _target(f"retain-{obstacle}"), branch=True, hold=True, owner=identity)
        if obstacle == "unintegrated_commit":
            (trial.path / "tracked.txt").write_text("未統合\n", encoding="utf-8")
            git_repository.commit_all(trial.path, "未統合コミット")
        elif obstacle == "dirty_tracked":
            (trial.path / "tracked.txt").write_text("未コミット変更\n", encoding="utf-8")
        elif obstacle == "untracked_file":
            (trial.path / "new.txt").write_text("未追跡\n", encoding="utf-8")
        if obstacle == "owner_alive":
            results = _retry()
            assert len(results) == 1 and not results[0].removed and "所有プロセスが生存" in results[0].reason
            assert trial.path.is_dir()
        owner.communicate()
    _wait_gone(identity)
    if obstacle != "owner_alive":
        results = _retry()
        assert len(results) == 1 and not results[0].removed
        assert trial.path.is_dir()
    assert trial_worktree.finish(trial.id, consumed=True, discard=True).removed
    _assert_removed(repo, trial)


@pytest.mark.parametrize("hold", [True, False])
def test_trial_archive_survives_gc_until_expiry(repo, monkeypatch, hold):
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        identity = process_identity.ProcessIdentity.of(owner.pid)
        assert identity
        trial = trial_worktree.create(repo, _target(), branch=True, owner=identity, hold=hold)
        owner.communicate()
    _wait_gone(identity)
    tracked = trial.path / "tracked.txt"
    tracked.write_text("committed", encoding="utf-8")
    head = git_repository.commit_all(trial.path, "commit")
    tracked.write_text("staged", encoding="utf-8")
    git_repository.run_git(trial.path, "add", "tracked.txt")
    tracked.write_text("modified", encoding="utf-8")
    (trial.path / "new.txt").write_text("new", encoding="utf-8")
    (trial.path / "build.ignored").write_text("ignored", encoding="utf-8")
    stamp = 1800000000
    monkeypatch.setattr(trial_worktree.time, "time", lambda: stamp)
    assert not _one_retry().removed
    stamp += 7 * 86400 - 1
    assert not _one_retry().removed
    stamp += 1
    result = _one_retry()
    assert result.removed, result.reason
    _assert_removed(repo, trial)
    ref = "refs/atk-trial-archive/" + trial.id
    git_repository.run_git(repo, "gc", "--prune=now")
    stamp += 30 * 86400 - 1
    assert not _retry()
    assert git_repository.git_output(repo, "rev-parse", ref + "^") == head
    assert git_repository.git_output(repo, "show", ref + ":tracked.txt") == "modified"
    assert git_repository.git_output(repo, "show", ref + "^2:tracked.txt") == "staged"
    assert git_repository.git_output(repo, "show", ref + ":new.txt") == "new"
    assert "build.ignored" not in git_repository.git_output(repo, "ls-tree", ref)
    stamp += 1
    assert not _retry()
    assert not git_repository.git_output(repo, "for-each-ref", ref)


def test_trial_removes_long_paths(repo):
    trial = trial_worktree.create(repo, _target())
    child = trial.path / ("a" * 130) / ("b" * 130) / "output.ignored"
    child.parent.mkdir(parents=True)
    child.write_text("output", encoding="utf-8")
    assert trial_worktree.finish(trial.id).removed
    _assert_removed(repo, trial)


def test_failed_archive_keeps_content_and_reports_failure(repo, monkeypatch):
    trial = trial_worktree.create(repo, _target(), branch=True)
    note = trial.path / "new.txt"
    note.write_text("pending", encoding="utf-8")
    assert not trial_worktree.finish(trial.id).removed
    state = paths.state_root()
    file = trial_registry.record_file(state, trial.id)
    old = json.loads(file.read_text(encoding="utf-8"))
    old["recovering_owner"] = None
    old["inactive_since"] -= 8 * 86400
    file.write_text(json.dumps(old), encoding="utf-8")
    original = trial_git.git

    def fail_archive(path, *args, **kwargs):
        if args[0] == "commit-tree":
            raise OSError("disk full")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(trial_git, "git", fail_archive)
    result = managed_temp.sweep_managed_temp(
        now=datetime.datetime.now(datetime.UTC), force=True, retry_trials=trial_worktree.retry_for_sweep
    )
    assert trial.path not in result.deleted
    assert note.read_text(encoding="utf-8") == "pending"
    report = json.loads((state / ".sweep" / "last-trial-sweep.json").read_text(encoding="utf-8"))
    assert "控えを保存できない" in report["retained"][trial.id]


@pytest.mark.parametrize("operation", ["create", "finish"])
@pytest.mark.parametrize("released", [True, False], ids=["released", "held"])
def test_operation_waits_for_a_running_sweep(repo, monkeypatch, capsys, operation, released):
    trial = trial_worktree.create(repo, _target()) if operation == "finish" else None
    argv = ["finish", trial.id] if trial else ["create", str(_target()), "--repo", str(repo), "--owner-pid", str(os.getpid())]
    holder = (
        "import pathlib, sys\nfrom agent_toolkit._atk.managed_temp.sweep_lock import sweep_access\n"
        "with sweep_access(*map(pathlib.Path, sys.argv[1:])) as locked:\n"
        "    print(locked, flush=True)\n    sys.stdin.read()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", holder, str(paths.temp_root()), str(paths.state_root())],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as sweeping:
        assert sweeping.stdout is not None
        assert sweeping.stdout.readline().strip() == "True"
        started_at = git_repository.git_output(repo, "rev-parse", "HEAD")
        waits: list[float] = []

        def wait(seconds: float) -> None:
            waits.append(seconds)
            if released and sweeping.poll() is None:
                git_repository.run_git(repo, "commit", "--allow-empty", "-m", "待つ間のコミット")
                sweeping.communicate()

        clock = types.SimpleNamespace(sleep=wait, monotonic=lambda: len(waits) * 300.0)
        monkeypatch.setattr(sweep_lock, "time", clock)
        with pytest.raises(SystemExit) as finished:
            atk.main(["trial-worktree", *argv])
        sweeping.communicate()
    output = capsys.readouterr()
    assert len(waits) == (1 if released else 2)
    if operation == "create" and released:
        assert git_repository.git_output(_target(), "rev-parse", "HEAD") == started_at, "起動した時のコミットから作る"
    assert "managed-tempの掃引中。終了を最長" in output.err
    assert finished.value.code == (0 if released else 1)
    assert _target().exists() is ((operation == "create") is released)
    assert len(list(trial_registry.files(paths.state_root()))) == int(_target().exists())
    if not released:
        assert "同じコマンドを再実行する" in output.out + output.err
