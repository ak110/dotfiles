import json
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

from agent_toolkit._atk import lane_activity, trial_worktree
from agent_toolkit._atk.managed_temp import paths, trial_registry
from agent_toolkit._common import process_identity, session_activity
from agent_toolkit._testing.git_repository import leaf_git_commands  # noqa: F401  # pylint: disable=unused-import
from agent_toolkit._testing.trial_worktree_support import OVERLONG_WORD, assert_overlong_shell_body
from agent_toolkit._testing.trial_worktree_support import assert_removed as _assert_removed
from agent_toolkit._testing.trial_worktree_support import claude_bash_body as _claude_bash_body
from agent_toolkit._testing.trial_worktree_support import one_retry as _one_retry
from agent_toolkit._testing.trial_worktree_support import repo_fixture as repo_fixture
from agent_toolkit._testing.trial_worktree_support import scan_processes_fixture as scan_processes_fixture
from agent_toolkit._testing.trial_worktree_support import target as _target
from agent_toolkit._testing.trial_worktree_support import wait_gone as _wait_gone

pytestmark = [pytest.mark.windows, pytest.mark.usefixtures("leaf_git_commands")]


def _waiting_shell(pid: int, repo: pathlib.Path, *, cwd: pathlib.Path | None = None, argument: str | None = None):
    """別の会話の`atk agents wait`を待つBashツールのシェル（展開を含み参照先を確定できない本文）。  pyfltr: allow-comment"""
    command = f"ATK={repo.parent / 'atk'}; timeout 3000 $ATK agents wait > {repo.parent / 'merge3-review.txt'} 2>&1"
    body = _claude_bash_body(repo.parent.resolve(), f"{command} && printf '%s\\n' {OVERLONG_WORD}")
    assert_overlong_shell_body(body)
    argv = ["/bin/bash", "-c", body, *([argument] if argument is not None else [])]
    return SimpleNamespace(
        pid=pid,
        info={"username": psutil.Process().username()},
        cwd=lambda: str(cwd if cwd is not None else repo),
        cmdline=lambda: argv,
    )


def _owned_trial(repo: pathlib.Path) -> trial_registry.Trial:
    owner = process_identity.ProcessIdentity.of(os.getpid())
    assert owner is not None
    return trial_worktree.create(repo, _target(), branch=True, owner=owner)


def _saved(trial: trial_registry.Trial) -> dict:
    return json.loads(trial_registry.record_file(paths.state_root(), trial.id).read_text(encoding="utf-8"))


@pytest.mark.skipif(os.name != "posix", reason="観測したBashツールの本文の形をPOSIXのパスで再現する")
def test_finish_ignores_undetermined_shell_outside_owner_descendants(repo, scan_processes, monkeypatch):
    trial = _owned_trial(repo)
    monkeypatch.setattr(lane_activity, "_external_process_paths", scan_processes)
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter((_waiting_shell(-43, repo),)))
    monkeypatch.setattr(trial_worktree, "_descends_from", lambda pid, _owner: pid != -43)

    assert trial_worktree.finish(trial.id) == trial_worktree.Result(trial.path, True)
    _assert_removed(repo, trial)


@pytest.mark.skipif(os.name != "posix", reason="観測したBashツールの本文の形をPOSIXのパスで再現する")
def test_owner_descendant_shell_holds_even_after_removing_phase(repo, scan_processes, monkeypatch):
    trial = _owned_trial(repo)
    monkeypatch.setattr(lane_activity, "_external_process_paths", scan_processes)

    def processes(_attrs):
        # 2回目の未使用確認（phaseがremovingになった後）だけに子孫のシェルが現れる。  # pyfltr: allow-comment
        return iter((_waiting_shell(-44, repo),) if _saved(trial)["phase"] == "removing" else ())

    monkeypatch.setattr(psutil, "process_iter", processes)
    monkeypatch.setattr(trial_worktree, "_descends_from", lambda pid, _owner: pid == -44)

    result = trial_worktree.finish(trial.id)

    assert not result.removed
    assert f"回収を保留した（pid=-44、{lane_activity.Uncertainty.SHELL.value}）" in result.reason
    assert f"所有者（pid={os.getpid()}）の子孫に限って" in result.reason
    assert trial.path.is_dir()


@pytest.mark.skipif(os.name != "posix", reason="観測したBashツールの本文の形をPOSIXのパスで再現する")
def test_finish_retry_keeps_owner_scope_after_held_failure(repo, scan_processes, monkeypatch):
    trial = _owned_trial(repo)
    monkeypatch.setattr(lane_activity, "_external_process_paths", scan_processes)
    monkeypatch.setattr(trial_worktree, "_descends_from", lambda pid, _owner: pid == -44)
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter((_waiting_shell(-44, repo),)))

    assert not trial_worktree.finish(trial.id).removed
    saved = _saved(trial)
    assert saved["owner"] is None and saved["recovering_owner"]["pid"] == os.getpid()

    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter((_waiting_shell(-43, repo),)))
    assert trial_worktree.finish(trial.id) == trial_worktree.Result(trial.path, True)
    _assert_removed(repo, trial)


def _trial_with_exited_owner(repo: pathlib.Path) -> trial_registry.Trial:
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as child:
        try:
            owner = process_identity.ProcessIdentity.of(child.pid)
            assert owner is not None
            trial = trial_worktree.create(repo, _target(), branch=True, owner=owner, discard=True)
        finally:
            child.terminate()
    _wait_gone(owner)
    return trial


def _install_hosts(monkeypatch, *, caller: bool, lineage: dict[str, bool | None]) -> None:
    """呼び出し元（caller）と他の会話（other）の対話CLIを置き、シェルの系統を決める。  pyfltr: allow-comment"""
    identities = {}
    for name, pid in (("caller", os.getpid()), ("other", os.getppid())):
        identity = process_identity.ProcessIdentity.of(pid)
        assert identity is not None
        identities[name] = identity
    hosts = {name: session_activity.HostProcess("claude", identity) for name, identity in identities.items()}
    monkeypatch.setattr(session_activity, "host_process", lambda: hosts["caller"] if caller else None)
    monkeypatch.setattr(session_activity, "host_processes", lambda: tuple(hosts.values()))
    names = {identity: name for name, identity in identities.items()}
    monkeypatch.setattr(trial_worktree, "_descends_from", lambda _pid, owner: lineage.get(names.get(owner, ""), False))


@pytest.mark.skipif(os.name != "posix", reason="観測したBashツールの本文の形をPOSIXのパスで再現する")
@pytest.mark.parametrize(
    ("caller", "lineage", "held"),
    [
        (True, {"other": True}, None),
        (False, {"other": True}, None),
        (True, {"caller": True, "other": True}, "回収を呼んだ会話の対話CLIの子孫"),
        (True, {"caller": None}, "親を辿れない"),
        (True, {}, "どの対話CLIの子孫とも確かめられない"),
        (False, {}, "どの対話CLIの子孫とも確かめられない"),
    ],
    ids=["other-session", "caller-outside-cli", "caller-session", "untraceable", "no-session", "no-session-outside-cli"],
)
def test_retry_after_owner_exit_scopes_undetermined_shell_by_session(repo, scan_processes, monkeypatch, caller, lineage, held):
    trial = _trial_with_exited_owner(repo)
    monkeypatch.setattr(lane_activity, "_external_process_paths", scan_processes)
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter((_waiting_shell(-43, repo),)))
    _install_hosts(monkeypatch, caller=caller, lineage=lineage)

    if held is None:
        assert trial_worktree.finish(trial.id) == trial_worktree.Result(trial.path, True)
        _assert_removed(repo, trial)
        return
    for result in (trial_worktree.finish(trial.id), _one_retry()):
        assert not result.removed
        assert f"回収を保留した（pid=-43、{lane_activity.Uncertainty.SHELL.value}）" in result.reason
        assert "所有者が記録に無いか終了しているため、" + held in result.reason
    assert trial.path.is_dir()


@pytest.mark.skipif(os.name != "posix", reason="観測したBashツールの本文の形をPOSIXのパスで再現する")
@pytest.mark.parametrize(("reference", "expected"), [("cwd", "使用中: pid=-43"), ("argument", "資源を参照中: pid=-43")])
@pytest.mark.parametrize("owner_alive", [True, False], ids=["owner-alive", "owner-exited"])
def test_unrelated_process_with_determined_trial_reference_still_holds(
    repo, scan_processes, monkeypatch, reference, expected, owner_alive
):
    trial = _owned_trial(repo) if owner_alive else _trial_with_exited_owner(repo)
    shell = (
        _waiting_shell(-43, repo, cwd=trial.path)
        if reference == "cwd"
        else _waiting_shell(-43, repo, argument=str(trial.path / "tracked.txt"))
    )
    monkeypatch.setattr(lane_activity, "_external_process_paths", scan_processes)
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: iter((shell,)))
    monkeypatch.setattr(trial_worktree, "_descends_from", lambda _pid, _owner: False)

    result = trial_worktree.finish(trial.id)

    assert not result.removed and expected in result.reason
    assert trial.path.is_dir()


def test_descends_from_follows_parents_to_the_owner():
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as child:
        try:
            current = process_identity.ProcessIdentity.of(os.getpid())
            other = process_identity.ProcessIdentity.of(child.pid)
            assert current is not None and other is not None
            assert trial_worktree._descends_from(child.pid, current) is True  # pylint: disable=protected-access
            assert trial_worktree._descends_from(os.getpid(), current) is True  # pylint: disable=protected-access
            # 親を辿りきれない環境（Windowsで親が先に終わった場合など）では判定不能として保留側に倒す。  # pyfltr: allow-comment
            assert trial_worktree._descends_from(os.getpid(), other) in {False, None}  # pylint: disable=protected-access
            if os.name == "posix":
                assert trial_worktree._descends_from(os.getpid(), other) is False  # pylint: disable=protected-access
        finally:
            child.terminate()
    assert trial_worktree._descends_from(-1, current) is None  # pylint: disable=protected-access


@pytest.mark.parametrize("stop", ["access_denied", "reused_pid"])
def test_descends_from_finds_owner_even_when_ancestors_above_it_cannot_be_followed(monkeypatch, stop):
    """所有者より上の親を辿れない時（Windowsの権限の拒否やPIDの再利用）も、所有者に届けば子孫とする。  pyfltr: allow-comment"""
    owner_pid = os.getpid()
    original = process_identity.parent

    def parent(process: psutil.Process) -> psutil.Process | None:
        if process.pid != owner_pid:
            return original(process)
        if stop == "access_denied":
            raise psutil.AccessDenied(process.pid)
        return None

    monkeypatch.setattr(process_identity, "parent", parent)
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as child:
        try:
            current = process_identity.ProcessIdentity.of(owner_pid)
            other = process_identity.ProcessIdentity.of(child.pid)
            assert current is not None and other is not None
            assert trial_worktree._descends_from(child.pid, current) is True  # pylint: disable=protected-access
            assert trial_worktree._descends_from(owner_pid, current) is True  # pylint: disable=protected-access
            # 所有者に届かず上の親を辿りきれない時は、子孫でないと言い切れない。  # pyfltr: allow-comment
            assert trial_worktree._descends_from(owner_pid, other) is None  # pylint: disable=protected-access
        finally:
            child.terminate()


@pytest.mark.parametrize(
    ("kind", "explained"), [(lane_activity.Uncertainty.SHELL, True), (lane_activity.Uncertainty.PATH, False)]
)
def test_hold_reason_explains_owner_scope_only_for_shell_uncertainty(monkeypatch, kind, explained):
    owner = process_identity.ProcessIdentity.of(os.getpid())
    assert owner is not None
    monkeypatch.setattr(trial_worktree, "_descends_from", lambda _pid, _owner: True)

    reason = trial_worktree._uncertain_reference(  # pylint: disable=protected-access
        [(-43, kind)],
        trial_worktree._InvocationReferences(),
        owner,  # pylint: disable=protected-access
    )

    assert reason is not None and kind.value in reason
    assert ("子孫に限って" in reason) is explained
