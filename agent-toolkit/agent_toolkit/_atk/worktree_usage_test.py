from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import sys
import time
import typing
from typing import Any

import psutil
import pytest

from agent_toolkit import atk
from agent_toolkit._atk import agents_exit_session, lane
from agent_toolkit._atk import worktree_usage as _lane_activity
from agent_toolkit._common import (
    process_identity,
    session_activity,
    session_layout,
    session_registry,
    session_release,
    state_paths,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import worktrees as git_worktrees
from agent_toolkit._testing import git_repository, legacy_registry
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_setup
from agent_toolkit._testing.lane_support import (
    _create,
    _create_args,
    _create_in,
    _invoke,
    allow_lanes,
    hold_leases,
    partially_integrated,
    settle,
)
from agent_toolkit._testing.session_release_support import held_registry_lock, retained_executor

pytestmark = pytest.mark.usefixtures("own_process_tree")

_LEASED_WI = "20261023-000000-001.md"


def _lease_lane_wi(monkeypatch: pytest.MonkeyPatch, holder: str) -> dict[str, str | None]:
    return hold_leases(monkeypatch, {_LEASED_WI: holder})


def _commit_unmerged(worktree: pathlib.Path) -> None:
    (worktree / "unmerged.txt").write_text("未統合の成果", encoding="utf-8")
    git_repository.commit_all(worktree, "未統合の成果")


def test_agent_lane_create_returns_handoff_without_copying_large_history(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, first = _create(tmp_path, monkeypatch, capsys)
    record = pathlib.Path(first["record_path"])
    stored = json.loads(record.read_text(encoding="utf-8"))
    stored["previous_integration"] = {"phase": "finalized", "verification_output": "計測記録" * 8000}
    stored["procedure_results"] = {"prepare": {"record_path": "prepare.json", "stdout_path": "stdout", "stderr_path": "stderr"}}
    record.write_text(json.dumps(stored), encoding="utf-8")
    monkeypatch.setattr(lane, "is_agent_environment", lambda: True)

    code, result, stderr = _invoke(capsys, *_create_args(repo))
    assert code == 0, stderr
    assert result["record_path"] == str(record)
    assert result["worktree"] == first["worktree"]
    assert result["initial_head"] == first["initial_head"]
    assert result["base_branch"] == first["base_branch"]
    assert result["prepare"] == stored["procedure_results"]["prepare"]
    assert result["ready"] and result["reused"]
    assert len(json.dumps(result).encode()) < 4096
    assert json.loads(record.read_text(encoding="utf-8"))["previous_integration"] == stored["previous_integration"]


@pytest.mark.parametrize("condition", ["leased", "unmerged", "active-session", "identity-less-session"])
@pytest.mark.cpu_limit(
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大2.114秒。"
)
def test_delete_preserves_unfinished_work_and_recovers_after_condition_is_resolved(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], condition: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    leases = None
    if condition == "leased":
        leases = _lease_lane_wi(monkeypatch, "lane-test-session")
    elif condition == "unmerged":
        _commit_unmerged(worktree)
    else:
        owner = session_registry.owner_process()
        assert owner is not None
        processes = (owner,) if condition == "active-session" else ()
        legacy_registry.publish(
            "child", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(worktree), processes=processes
        )
    code, held, _stderr = _invoke(capsys, "delete")
    assert code == 1 and held["retained"] and worktree.is_dir()
    assert pathlib.Path(record["record_path"]).is_file()
    before = pathlib.Path(record["record_path"]).read_bytes()
    code, listed, stderr = _invoke(capsys, "delete", "--list", "--session-id", "lane-test-session")
    assert code == 0, stderr
    assert listed["records"][0]["record_path"] == record["record_path"]
    assert pathlib.Path(record["record_path"]).read_bytes() == before
    if leases is not None:
        leases.clear()
    elif condition == "unmerged":
        git_repository.run_git(repo, "merge", "--ff-only", record["branch"])
    else:
        legacy_registry.publish("child", state=legacy_registry.PublicationState.RESULT_COMPLETED, cwd=str(worktree))
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大1.764秒。"
)
def test_delete_treats_session_whose_recorded_processes_exited_as_finished(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    with subprocess.Popen([sys.executable, "-c", "pass"]) as exited:
        identity = session_registry.ProcessIdentity.of(exited.pid)
        exited.wait()
    assert identity is not None
    legacy_registry.publish(
        "child", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(worktree), processes=(identity,)
    )
    assert lane._session_activity(worktree.resolve()) is None
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大2.011秒。"
)
def test_cleanup_uses_branch_refs_when_tags_have_the_same_names(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    _commit_unmerged(worktree)
    git_repository.run_git(repo, "tag", "main", f"refs/heads/{record['branch']}")
    git_repository.run_git(repo, "tag", record["branch"], "refs/heads/main")
    code, held, _stderr = _invoke(capsys, "delete")
    assert code == 1 and held["retained"] and worktree.is_dir()
    git_repository.run_git(repo, "merge", "--ff-only", f"refs/heads/{record['branch']}")
    code, removed, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert removed["removed"] == ["lane-01"] and not worktree.exists()
    refs = git_repository.git_output(repo, "for-each-ref", "--format=%(refname)").splitlines()
    assert f"refs/heads/{record['branch']}" not in refs
    assert f"refs/tags/{record['branch']}" in refs and "refs/tags/main" in refs


@pytest.mark.cpu_limit(
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大1.978秒。"
)
def test_live_external_process_holds_worktree_until_it_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    with subprocess.Popen(
        [sys.executable, "-c", "import sys;print('ready',flush=True);sys.stdin.read()"],
        cwd=record["worktree"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as child:
        assert child.stdout is not None and child.stdout.readline().strip() == "ready"
        try:
            code, held, _stderr = _invoke(capsys, "delete")
            assert code == 1 and held["retained"] and pathlib.Path(record["worktree"]).is_dir()
        finally:
            child.communicate(input="", timeout=30)
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]


@pytest.mark.parametrize("terminal", [False, True])
@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "実Git worktreeと生存所有者を保持し、稼働中/無応答で回収を拒否する代表2条件。"
        "同じ最小実境界群の所有CPU観測を基準に、通常上限と分ける。"
    ),
)
def test_lane_preserves_session_when_running_or_owner_unresponsive(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], terminal: bool
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    owner = session_registry.owner_process()
    assert owner is not None
    legacy_registry.publish(
        "held-session",
        state=legacy_registry.PublicationState.RESULT_COMPLETED
        if terminal
        else legacy_registry.PublicationState.PENDING_RUNNING,
        cwd=record["worktree"],
        processes=(owner,),
    )
    monkeypatch.setattr(_lane_activity, "_RELEASE_WAIT_SECONDS", 0.02)
    code, held, _stderr = _invoke(capsys, "delete")
    assert code == 1
    reason = held["retained"][0]["reason"]
    command = "atk agents stop held-session" if terminal else "atk agents kill held-session --stop"
    assert f"`{command}`" in reason and "`atk lane delete`" in reason
    with pytest.raises(SystemExit, match="0"):
        atk.main([*command.split()[1:3], "--help"])
    published = capsys.readouterr().out
    assert command.split()[2] in published and (terminal or "--stop" in published)
    if not terminal:
        assert reason.index("自然終了") < reason.index("atk agents wait") < reason.index("stop") < reason.index("lane delete")
        assert session_registry.resolve("held-session").state is session_registry.Resolution.RUNNING
    assert pathlib.Path(record["worktree"]).is_dir()
    requests = list(session_registry.registry_directory().glob("*.release-*"))
    if terminal:
        (request,) = requests
        assert request.suffix == ".release-request"
        packet = json.loads(request.read_text(encoding="utf-8"))
        assert packet["request_id"] == request.stem
        assert packet["session_id"] == "held-session"
        assert "result" not in packet
    else:
        assert not requests


@pytest.mark.skipif(os.name != "posix", reason="POSIXの権限の補いを検証する")
def test_prepare_unignored_asks_git_once_and_keeps_ignored_permissions(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={".gitignore": "ignored/\n*.log\n!keep.log\n"})
    (repo / "data").mkdir()
    for index in range(20):
        (repo / "data" / f"{index}.txt").touch()
    for name in ("plain", "ignored", "data/ignored", "keep.log", "drop.log", ":odd", " 空白\n"):
        (repo / name).mkdir()
        (repo / name).chmod(0)
    (repo / "data").chmod(0)
    commands: list[list[str]] = []
    command_line = _lane_activity.git_command.command_line

    def recorded(arguments: Any) -> list[str]:
        commands.append(list(arguments))
        return command_line(arguments)

    monkeypatch.setattr(_lane_activity.git_command, "command_line", recorded)
    try:
        _lane_activity.prepare_unignored(repo)
        assert [arguments[0] for arguments in commands] == ["ls-files", "check-ignore"]
        modes = {name: (repo / name).stat().st_mode & 0o777 for name in ("ignored", "data/ignored", "drop.log")}
        assert set(modes.values()) == {0}, modes
        for name in ("plain", "data", "keep.log", ":odd", " 空白\n"):
            assert (repo / name).stat().st_mode & 0o700 == 0o700, name
    finally:
        for name in ("ignored", "drop.log", "data", "data/ignored"):
            (repo / name).chmod(0o700)


@pytest.mark.parametrize("condition", ["collected", "uncollected", "executor"])
@pytest.mark.cpu_limit(
    1.5, reason="実Git worktreeと生存所有者を保持し、終了・回収の証拠ごとに解放か保持かを判定する代表3条件。"
)
def test_lane_skips_owner_release_only_for_exited_and_collected_session(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], condition: str
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"]).resolve()
    owner = session_registry.owner_process()
    assert owner is not None
    with subprocess.Popen(
        [sys.executable, "-c", "import sys;sys.stdin.read()"], cwd=tmp_path, stdin=subprocess.PIPE
    ) as executor:
        try:
            processes = (owner,)
            if condition == "executor":
                identity = session_registry.ProcessIdentity.of(executor.pid)
                assert identity is not None
                processes = (owner, identity)
            legacy_registry.publish(
                "reviewer",
                state=legacy_registry.PublicationState.RESULT_COMPLETED,
                cwd=str(worktree),
                turn_seq=2,
                processes=processes,
            )
            results = session_layout.results_directory("lane-root", state_paths.state_dir())
            results.mkdir(parents=True)
            session_layout.published_markers_directory(results, "reviewer").mkdir(parents=True)
            (session_layout.published_markers_directory(results, "reviewer") / f"2-{'0' * 64}").touch()
            if condition == "uncollected":
                (results / "reviewer.json").write_text('{"status":"completed","turn_seq":2}', encoding="utf-8")
            monkeypatch.setattr(_lane_activity, "_RELEASE_WAIT_SECONDS", 0.02)

            activity = lane._worktree_activity(worktree)
        finally:
            executor.communicate(input=b"")
    requests = list(session_registry.registry_directory().glob("*.release-*"))
    if condition == "collected":
        assert activity is None and not requests
        assert session_registry.resolve("reviewer").state is session_registry.Resolution.TERMINAL
    else:
        assert activity is not None and "reviewer" in activity and "解放応答" in activity
        assert len(requests) == 1


@pytest.mark.cpu_limit(
    1.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大0.640秒。"
)
def test_automatic_exit_keeps_unreleased_terminal_sessions_without_waiting(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    allow_lanes(monkeypatch, 2)
    repo, first = _create(tmp_path, monkeypatch, capsys)
    code, second, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, lane_id="lane-02")
    assert code == 0, stderr
    owner = session_registry.owner_process()
    assert owner is not None
    for index, record in enumerate((first, second)):
        legacy_registry.publish(
            f"unresponsive-{index}",
            state=legacy_registry.PublicationState.RESULT_COMPLETED,
            cwd=record["worktree"],
            processes=(owner,),
        )

    original_request = session_release.request_release

    def immediate(*args: typing.Any, deadline: float, **kwargs: typing.Any) -> str | None:
        assert deadline <= time.monotonic(), "自動終了が終了資源の解放待機へ進んだ"
        return original_request(*args, deadline=deadline, **kwargs)

    monkeypatch.setattr(session_release, "request_release", immediate)
    with held_registry_lock("unresponsive-0"):
        monkeypatch.setattr(agents_exit_session, "request_termination", lambda **_kwargs: ("unsupported", None))
        with pytest.raises(SystemExit) as ended:
            atk.main(["agents-exit-session"])
        assert ended.value.code == 0
        observed = json.loads(capsys.readouterr().out)
        assert observed["exit_session_invoked"] is True
        result = observed["lane_cleanup"]
    assert not result["removed"] and len(result["retained"]) == 2
    for index, (record, held) in enumerate(zip((first, second), result["retained"], strict=True)):
        assert f"unresponsive-{index}" in held["reason"] and "解放応答" in held["reason"]
        assert held["next_action"] and pathlib.Path(record["record_path"]).is_file()
        assert pathlib.Path(record["worktree"]).is_dir()
        assert record["branch"] in git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
    assert pathlib.Path(result["result_path"]).is_file()
    requests = list(session_registry.registry_directory().glob("*.release-*"))
    assert len(requests) == 2
    sessions = set()
    for request in requests:
        assert request.suffix == ".release-request"
        packet = json.loads(request.read_text(encoding="utf-8"))
        assert packet["request_id"] == request.stem
        assert "result" not in packet
        sessions.add(packet["session_id"])
    assert sessions == {"unresponsive-0", "unresponsive-1"}


@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大1.685秒。"
)
def test_exit_entrypoint_cleans_resources_even_when_interactive_host_is_unidentified(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)

    def unsupported(**_kwargs: Any) -> tuple[str, None]:
        return "unsupported", None

    monkeypatch.setattr(agents_exit_session, "request_termination", unsupported)
    with pytest.raises(SystemExit) as ended:
        atk.main(["agents-exit-session"])
    assert ended.value.code == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["status"] == "unsupported" and observed["lane_cleanup"]["removed"] == ["lane-01"]
    assert not pathlib.Path(record["worktree"]).exists()


@pytest.mark.parametrize("location", ["target-root", "target-direct", "nested-worktree"])
@pytest.mark.cpu_limit(
    2.0,
    reason="レーンのworktreeの外（統合先・その直下・入れ子のworktree）をcwdに持つ担当で統合を止めない代表3条件。",
)
def test_integrate_ignores_session_outside_the_lane_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], location: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    cwd = {"target-root": repo, "target-direct": repo / "direct"}.get(location, repo / ".claude/worktrees/other")
    if location == "nested-worktree":
        git_repository.run_git(repo, "worktree", "add", "-b", "other", str(cwd))
    legacy_registry.publish("other-writer", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(cwd))
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, record["initial_head"]))
    assert code == 0 and result["phase"] == "finalized", stderr


@pytest.mark.cpu_limit(
    1.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大0.739秒。"
)
def test_worktree_activity_ignores_nested_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    nested = worktree / ".claude/worktrees/nested"
    git_repository.run_git(worktree, "worktree", "add", "-b", "nested", str(nested))
    legacy_registry.publish("nested-writer", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(nested))
    assert lane._worktree_activity(worktree) is None
    legacy_registry.publish("direct-writer", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(worktree))
    assert "direct-writer" in (lane._worktree_activity(worktree) or "")


@pytest.mark.parametrize("source", ["cwd", "argv"])
@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "プロセス列挙は代用し、実Git worktreeの入れ子所属だけをcwd/argvで検収する。"
        "同じ最小実境界群の所有CPU観測を基準に、通常上限と分ける。"
    ),
)
def test_process_activity_ignores_nested_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    nested = worktree / ".claude/worktrees/nested"
    git_repository.run_git(worktree, "worktree", "add", "-b", "nested", str(nested))
    location = nested

    class Process:
        pid = 12345
        info = {"username": lane.psutil.Process().username()}

        def cwd(self) -> str:
            return str(location if source == "cwd" else tmp_path)

        def cmdline(self) -> list[str]:
            return ["program", f"--file={location / 'file'}"] if source == "argv" else ["program"]

    monkeypatch.setattr(lane.psutil, "process_iter", lambda *_args, **_kwargs: [Process()])
    assert lane._process_activity(worktree) is None
    location = worktree
    assert lane._process_activity(worktree)


@pytest.mark.skipif(os.name == "nt", reason="シンボリックリンクの作成権限に依存しないPOSIXで確かめる")
def test_process_activity_follows_symlinked_cwd_and_argument(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    link = tmp_path / "link"
    link.symlink_to(worktree, target_is_directory=True)
    sources: dict[str, Any] = {"cwd": str(tmp_path), "argv": ["program"]}

    class Process:
        pid = 12345
        info = {"username": lane.psutil.Process().username()}

        def cwd(self) -> str:
            return sources["cwd"]

        def cmdline(self) -> list[str]:
            return sources["argv"]

    monkeypatch.setattr(lane.psutil, "process_iter", lambda *_args, **_kwargs: [Process()])
    assert lane._process_activity(worktree) is None
    sources["cwd"] = str(link)
    assert lane._process_activity(worktree)
    sources.update(cwd=str(tmp_path), argv=["program", f"--file={link / 'file'}"])
    assert lane._process_activity(worktree)


def test_process_activity_skips_arguments_that_cannot_be_resolved(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    busy = tmp_path / "busy-pipe"

    class Process:
        pid = 12345
        info = {"username": lane.psutil.Process().username()}

        def cwd(self) -> str:
            return str(tmp_path)

        def cmdline(self) -> list[str]:
            return ["program", str(busy), f"--file={worktree / 'file'}"]

    original = pathlib.Path.resolve

    def resolve(self: pathlib.Path, strict: bool = False) -> pathlib.Path:
        if self == busy:
            raise OSError(231, "All pipe instances are busy", str(busy))
        return original(self, strict=strict)

    monkeypatch.setattr(pathlib.Path, "resolve", resolve)
    monkeypatch.setattr(lane.psutil, "process_iter", lambda *_args, **_kwargs: [Process()])
    assert lane._process_activity(worktree)


def test_process_activity_resolves_registered_roots_once_per_scan(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])

    class Process:
        pid = 12345
        info = {"username": lane.psutil.Process().username()}

        def cwd(self) -> str:
            return str(tmp_path)

        def cmdline(self) -> list[str]:
            return ["program", f"--file={tmp_path / 'a'}", str(tmp_path / "b")]

    preparations = []
    original = git_worktrees.resolve_worktrees

    def counted(entries):
        preparations.append(1)
        return original(entries)

    monkeypatch.setattr(git_worktrees, "resolve_worktrees", counted)
    monkeypatch.setattr(lane.psutil, "process_iter", lambda *_args, **_kwargs: [Process() for _ in range(50)])
    assert lane._process_activity(worktree) is None
    assert len(preparations) == 1


@pytest.mark.parametrize("entrypoint", ["delete", "cli", "residual"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.cpu_limit(
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大2.191秒。"
)
@pytest.mark.timeout(20)
async def test_lane_releases_retained_executor_through_owner_monitor(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entrypoint: str,
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    monkeypatch.setattr(_lane_activity, "_RELEASE_WAIT_SECONDS", 5.0)
    async with retained_executor(
        pathlib.Path(record["worktree"]),
        dict(os.environ),
        monkeypatch,
        keep_executor=entrypoint == "residual",
    ) as retained:
        if entrypoint == "cli":
            command = await asyncio.to_thread(
                subprocess.run,
                [
                    sys.executable,
                    str(pathlib.Path(atk.__file__).resolve()),
                    "lane",
                    "delete",
                    "--session-id",
                    "lane-test-session",
                ],
                cwd=repo,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            code, result, stderr = command.returncode, json.loads(command.stdout), command.stderr
        else:
            code, result, stderr = await asyncio.to_thread(_invoke, capsys, "delete")
        if entrypoint == "residual":
            assert code == 1 and retained.executor.poll() is None
            assert retained.session_id in result["retained"][0]["reason"]
            assert "stop" in result["retained"][0]["reason"]
            assert pathlib.Path(record["worktree"]).is_dir()
            assert session_registry.resolve(retained.session_id).state is session_registry.Resolution.RELEASED
            return
        assert code == 0, stderr
        assert retained.executor.poll() == 0
        assert retained.release_calls == [retained.session_id]
        assert session_registry.resolve(retained.session_id).state is session_registry.Resolution.RELEASED
        assert result["removed"] == ["lane-01"]
        assert not pathlib.Path(record["worktree"]).exists()
        branches = git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
        assert record["branch"] not in branches
        (request,) = session_registry.registry_directory(retained.state_root).glob("*.release-*")
        assert request.suffix in {".release-request", ".release-request-result"}
        packet = json.loads(request.read_text(encoding="utf-8"))
        assert packet["request_id"] == request.stem
        assert packet["session_id"] == retained.session_id
        assert retained.wait_result() == 0
        assert json.loads(capsys.readouterr().out)["agent_message"] == "回収後も受領する結果"
        with pytest.raises(ActionableError, match="作業ディレクトリが存在しない") as missing:
            await retained.resume("再開")
        assert f"`atk agents start --handoff-from`に`{retained.session_id}`" in missing.value.next_action
        pathlib.Path(record["worktree"]).mkdir(parents=True)
        resumed = await retained.resume("再開")
        assert resumed["delivery"] == "reply_started"


@pytest.mark.parametrize("operation", ["delete", "recover"])
@pytest.mark.parametrize("activity", ["external-process", "new-session"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.cpu_limit(
    4.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大2.419秒。"
)
async def test_lane_returns_independent_activity_after_owner_release_without_repeating(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    activity: str,
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    if operation == "recover":
        partially_integrated(record, (_LEASED_WI, "20261023-000000-002.md"))
        argv: tuple[str, ...] = ("delete", "--suspend", "--lane", "lane-01")
    else:
        argv = ("delete",)
    original_activity = lane._session_activity  # noqa: SLF001
    checks = 0

    def independent_usage(path: pathlib.Path, *_args: object) -> str | None:
        nonlocal checks
        checks += 1
        assert checks == 1, "所有側の解放完了後も独立した使用を反復照会した"
        if activity == "new-session":
            legacy_registry.publish("new-user", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(path))
        return original_activity(path)

    async with retained_executor(worktree, dict(os.environ), monkeypatch) as retained:
        with subprocess.Popen(
            [sys.executable, "-c", "import sys;print('ready',flush=True);sys.stdin.read()"],
            cwd=worktree,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ) as external:
            assert external.stdout is not None and external.stdout.readline().strip() == "ready"
            monkeypatch.setattr(_lane_activity, "session_activity", independent_usage)
            try:
                code, result, stderr = await asyncio.to_thread(_invoke, capsys, *argv)
                assert code == 1, stderr
                reason = result["retained"][0]["reason"]
                assert ("new-user" if activity == "new-session" else "外部プロセス") in reason
                assert checks == 1 and retained.release_calls == [retained.session_id]
                assert session_registry.resolve(retained.session_id).state is session_registry.Resolution.RELEASED
                assert worktree.is_dir() and pathlib.Path(record["record_path"]).is_file()
                assert record["branch"] in git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
            finally:
                monkeypatch.setattr(_lane_activity, "session_activity", original_activity)
                external.communicate(input="", timeout=30)
                if activity == "new-session":
                    legacy_registry.publish(
                        "new-user", state=legacy_registry.PublicationState.RESULT_COMPLETED, cwd=str(worktree)
                    )
        code, result, stderr = await asyncio.to_thread(_invoke, capsys, *argv)
        assert code == 0, stderr
        if operation == "recover":
            assert not worktree.exists() and result["recovered"]
            assert record["branch"] in git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
        else:
            assert not worktree.exists() and result["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    1.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大0.734秒。"
)
def test_unreadable_registration_stops_destructive_operations_with_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    directory = session_registry.registry_directory()
    directory.mkdir(parents=True, exist_ok=True)
    broken = directory / "broken-writer.json"
    broken.write_text("{", encoding="utf-8")

    with pytest.raises(ValueError, match="担当登録を読めない") as raised:
        _lane_activity.running_sessions(pathlib.Path(record["worktree"]))
    error = str(raised.value)
    assert str(broken.resolve()) in error
    assert "atk agents show broken-writer" in error and "退避または削除" in error
    code, held, _stderr = _invoke(capsys, "delete")
    assert code == 1 and held["retained"] and pathlib.Path(record["worktree"]).is_dir()
    assert str(broken.resolve()) in held["retained"][0]["reason"]
    allow_lanes(monkeypatch, 2)
    code, created, stderr = _create_in(capsys, monkeypatch, "new-session", repo, lane_id="lane-02")
    assert code == 0, stderr
    assert created["ready"] and pathlib.Path(created["worktree"]).is_dir()
    code, discarded, _stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard")
    assert code == 1 and not discarded["removed"]
    reason = discarded["retained"][0]["reason"]
    assert str(broken.resolve()) in reason
    assert "atk agents show broken-writer" in reason and "退避または削除" in reason
    assert pathlib.Path(record["record_path"]).is_file() and pathlib.Path(record["worktree"]).is_dir()


@pytest.mark.cpu_limit(
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大2.205秒。"
)
def test_readable_registration_of_another_worktree_is_excluded_from_decision(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    elsewhere = repo / ".claude/worktrees/elsewhere"
    git_repository.run_git(repo, "worktree", "add", "-b", "elsewhere", str(elsewhere))
    legacy_registry.publish("elsewhere-writer", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(elsewhere))
    assert not _lane_activity.running_sessions(pathlib.Path(record["worktree"]))
    code, result, stderr = _invoke(capsys, "delete")
    assert code == 0 and not result["retained"], stderr


@pytest.mark.cpu_limit(3.0, reason="作業ツリーで動く実プロセスを、自分の会話のものとほかのものに見分ける。")
def test_own_conversation_is_not_counted_as_activity_but_others_are(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    monkeypatch.chdir(worktree)
    host = session_activity.HostProcess("claude", process_identity.ProcessIdentity.capture(psutil.Process()))
    monkeypatch.setattr(session_activity, "host_process", lambda: None)
    own = frozenset({"caller"})
    assert "外部プロセスが使用中" in (_lane_activity.worktree_activity(worktree) or "")
    assert _lane_activity.worktree_activity(worktree, own=own) is None

    with subprocess.Popen([sys.executable, "-c", "input()"], cwd=worktree, stdin=subprocess.PIPE) as other:
        assert f"pid={other.pid}" in (_lane_activity.worktree_activity(worktree, own=own) or "")
        monkeypatch.setattr(session_activity, "host_process", lambda: host)
        assert _lane_activity.worktree_activity(worktree, own=own) is None, "会話のCLIの下のプロセスは自分のもの"
        other.communicate(b"\n")

    for session_id in ("caller", "another"):
        legacy_registry.publish(
            session_id,
            state=legacy_registry.PublicationState.PENDING_RUNNING,
            cwd=str(worktree),
            launch_kind="delegate",
            launch_info=session_registry.LaunchInfo(label="exec-lane", prompt="依頼"),
            launcher_session_id=None,
        )
        activity = _lane_activity.worktree_activity(worktree, own=own)
        assert (activity is None) if session_id == "caller" else ("another" in (activity or ""))
