"""lane activityの契約を検証する。"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk import agents_exit_session, lane
from agent_toolkit._atk import lane_activity as _lane_activity
from agent_toolkit._common import session_layout, session_registry, session_release, state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import worktrees as git_worktrees
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_selection
from agent_toolkit._testing.lane_support import (
    _create,
    _create_args,
    _create_in,
    _invoke,
    _selection,
    allow_lanes,
    hold_leases,
    partially_integrated,
)
from agent_toolkit._testing.session_release_support import held_registry_lock, retained_executor

pytestmark = pytest.mark.usefixtures("own_process_tree")

_LEASED_WI = "20261023-000000-001.md"


def _lease_lane_wi(selected: pathlib.Path, monkeypatch: pytest.MonkeyPatch, holder: str) -> dict[str, str | None]:
    """lane-01の割当にWIを1件置き、そのWIを`holder`の会話がリース中（processing）にする。  pyfltr: allow-comment"""
    selected.write_text(
        yaml.safe_dump({"選定": [{"WI": _LEASED_WI, "レーン": "lane-01"}]}, allow_unicode=True), encoding="utf-8"
    )
    return hold_leases(monkeypatch, {_LEASED_WI: holder})


def _commit_unmerged(worktree: pathlib.Path) -> None:
    (worktree / "unmerged.txt").write_text("未統合の成果", encoding="utf-8")
    git_repository.commit_all(worktree, "未統合の成果")


def test_agent_lane_create_returns_handoff_without_copying_large_history(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, first = _create(tmp_path, monkeypatch, capsys)
    record = pathlib.Path(first["record_path"])
    stored = json.loads(record.read_text(encoding="utf-8"))
    stored["previous_integration"] = {"phase": "finalized", "verification_output": "計測記録" * 8000}
    stored["procedure_results"] = {"prepare": {"record_path": "prepare.json", "stdout_path": "stdout", "stderr_path": "stderr"}}
    record.write_text(json.dumps(stored), encoding="utf-8")
    monkeypatch.setattr(lane, "is_agent_environment", lambda: True)

    code, result, stderr = _invoke(capsys, *_create_args(repo, selected))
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
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大2.114秒。"
)
def test_delete_preserves_unfinished_work_and_recovers_after_condition_is_resolved(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], condition: str
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    leases = None
    if condition == "leased":
        leases = _lease_lane_wi(selected, monkeypatch, "lane-test-session")
    elif condition == "unmerged":
        _commit_unmerged(worktree)
    else:
        owner = session_registry.owner_process()
        assert owner is not None
        processes = (owner,) if condition == "active-session" else ()
        session_registry.publish(
            "child", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(worktree), processes=processes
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
        _selection(selected)
    elif condition == "unmerged":
        git_repository.run_git(repo, "merge", "--ff-only", record["branch"])
    else:
        session_registry.publish("child", state=session_registry.PublicationState.RESULT_COMPLETED, cwd=str(worktree))
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大1.764秒。"
)
def test_delete_treats_session_whose_recorded_processes_exited_as_finished(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    with subprocess.Popen([sys.executable, "-c", "pass"]) as exited:
        identity = session_registry.ProcessIdentity.of(exited.pid)
        exited.wait()
    assert identity is not None
    session_registry.publish(
        "child", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(worktree), processes=(identity,)
    )
    assert lane._session_activity(worktree.resolve()) is None  # pylint: disable=protected-access
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大2.011秒。"
)
def test_cleanup_uses_branch_refs_when_tags_have_the_same_names(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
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
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大1.978秒。"
)
def test_live_external_process_holds_worktree_until_it_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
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
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    owner = session_registry.owner_process()
    assert owner is not None
    session_registry.publish(
        "held-session",
        state=session_registry.PublicationState.RESULT_COMPLETED
        if terminal
        else session_registry.PublicationState.PENDING_RUNNING,
        cwd=record["worktree"],
        processes=(owner,),
    )
    monkeypatch.setattr(_lane_activity, "get_wait_timeout", lambda _bucket: 0.02)
    code, held, _stderr = _invoke(capsys, "delete")
    assert code == 1
    reason = held["retained"][0]["reason"]
    assert "held-session" in reason and "stop" in reason and "lane delete" in reason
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
        assert not session_release.pending()
    else:
        assert not requests


@pytest.mark.parametrize("condition", ["collected", "uncollected", "executor"])
@pytest.mark.cpu_limit(
    1.5, reason="実Git worktreeと生存所有者を保持し、終了・回収の証拠ごとに解放か保持かを判定する代表3条件。"
)
def test_lane_skips_owner_release_only_for_exited_and_collected_session(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], condition: str
) -> None:
    """所有側が無応答でも、実行プロセスの終了と結果の回収を両方観測できる終了済みの担当だけは保持の理由にしない。"""
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"]).resolve()
    owner = session_registry.owner_process()
    assert owner is not None
    # 実行プロセスはworktreeの外で動かし、外部プロセスの使用判定と区別する。
    with subprocess.Popen(
        [sys.executable, "-c", "import sys;sys.stdin.read()"], cwd=tmp_path, stdin=subprocess.PIPE
    ) as executor:
        try:
            processes = (owner,)
            if condition == "executor":
                identity = session_registry.ProcessIdentity.of(executor.pid)
                assert identity is not None
                processes = (owner, identity)
            session_registry.publish(
                "reviewer",
                state=session_registry.PublicationState.RESULT_COMPLETED,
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
            monkeypatch.setattr(_lane_activity, "get_wait_timeout", lambda _bucket: 0.02)

            activity = lane._worktree_activity(worktree)  # pylint: disable=protected-access
        finally:
            executor.communicate(input=b"", timeout=10)
    requests = list(session_registry.registry_directory().glob("*.release-*"))
    if condition == "collected":
        assert activity is None and not requests
        assert session_registry.resolve("reviewer").state is session_registry.Resolution.TERMINAL
    else:
        assert activity is not None and "reviewer" in activity and "解放応答" in activity
        assert len(requests) == 1


@pytest.mark.cpu_limit(
    1.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大0.640秒。"
)
def test_automatic_exit_keeps_unreleased_terminal_sessions_without_waiting(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """無応答の所有者を持つ複数登録を理由付きで保持し、解放待機を省いて終了要求と回収結果を返す。

    別プロセスが登録簿を書き込み中でも、そのロックを待たずに10秒の上限内で終える。
    """
    allow_lanes(monkeypatch, 2)
    repo, selected, first = _create(tmp_path, monkeypatch, capsys)
    code, second, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    owner = session_registry.owner_process()
    assert owner is not None
    for index, record in enumerate((first, second)):
        session_registry.publish(
            f"unresponsive-{index}",
            state=session_registry.PublicationState.RESULT_COMPLETED,
            cwd=record["worktree"],
            processes=(owner,),
        )

    def unexpected_wait(_bucket: str) -> float:
        pytest.fail("自動終了が終了資源の解放待機へ進んだ")

    monkeypatch.setattr(_lane_activity, "get_wait_timeout", unexpected_wait)
    started = lane.time.monotonic()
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
    assert not session_release.pending()
    assert lane.time.monotonic() - started < 10


@pytest.mark.cpu_limit(
    3.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大1.685秒。"
)
def test_exit_entrypoint_cleans_resources_even_when_interactive_host_is_unidentified(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """終了対象の識別と資源回収を分け、ホスト不明でも登録済みの安全な資源を回収する。"""
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)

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
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    cwd = {"target-root": repo, "target-direct": repo / "direct"}.get(location, repo / ".claude/worktrees/other")
    if location == "nested-worktree":
        git_repository.run_git(repo, "worktree", "add", "-b", "other", str(cwd))
    session_registry.publish("other-writer", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(cwd))
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps({"plans": [], "wis": [{"name": "20261023-000000-001.md", "commands": []}]}),
        encoding="utf-8",
    )
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, record["initial_head"]))
    assert code == 0 and result["phase"] == "finalized", stderr


@pytest.mark.cpu_limit(
    1.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大0.739秒。"
)
def test_worktree_activity_ignores_nested_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    nested = worktree / ".claude/worktrees/nested"
    git_repository.run_git(worktree, "worktree", "add", "-b", "nested", str(nested))
    session_registry.publish("nested-writer", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(nested))
    assert lane._worktree_activity(worktree) is None  # pylint: disable=protected-access
    session_registry.publish("direct-writer", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(worktree))
    assert "direct-writer" in (lane._worktree_activity(worktree) or "")  # pylint: disable=protected-access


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
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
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
    assert lane._process_activity(worktree) is None  # pylint: disable=protected-access
    location = worktree
    assert lane._process_activity(worktree)  # pylint: disable=protected-access


@pytest.mark.skipif(os.name == "nt", reason="シンボリックリンクの作成権限に依存しないPOSIXで確かめる")
def test_process_activity_follows_symlinked_cwd_and_argument(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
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
    assert lane._process_activity(worktree) is None  # pylint: disable=protected-access
    sources["cwd"] = str(link)
    assert lane._process_activity(worktree)  # pylint: disable=protected-access
    sources.update(cwd=str(tmp_path), argv=["program", f"--file={link / 'file'}"])
    assert lane._process_activity(worktree)  # pylint: disable=protected-access


def test_process_activity_skips_arguments_that_cannot_be_resolved(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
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
    assert lane._process_activity(worktree)  # pylint: disable=protected-access


@pytest.mark.skipif(os.name != "posix", reason="POSIXシェルのコマンド本文の走査を検証する")
@pytest.mark.parametrize(
    ("shell_arguments", "classified"),
    [
        (("-lc",), True),
        (("-ec",), True),
        (("-e", "-c"), True),
        (("--", "-c"), False),
        (("-o", "errexit", "-c"), True),
        (("-c", "-o", "pipefail"), True),
        (("--unknown", "-c"), False),
        (("script.sh",), False),
    ],
)
def test_overlong_shell_text_only_recovers_when_body_position_is_known(tmp_path, monkeypatch, shell_arguments, classified):
    prefix = tmp_path.resolve()
    body = f"fixture={prefix / ('x' * 5410)}\n:"
    process = SimpleNamespace(
        pid=12345,
        info={"username": lane.psutil.Process().username()},
        cwd=lambda: str(prefix),
        cmdline=lambda: ["bash", *shell_arguments, body],
    )
    monkeypatch.setattr(lane.psutil, "process_iter", lambda _attrs: iter((process,)))
    unresolved: list[tuple[int, _lane_activity.Uncertainty]] = []
    observations = list(_lane_activity._external_process_paths(unresolved=unresolved))  # pylint: disable=protected-access
    expected = [(prefix, "外部プロセスが使用中: pid=12345")]
    if classified:
        expected.append((prefix, "外部プロセスが資源を参照中: pid=12345"))
    assert observations == expected
    assert unresolved == ([] if classified else [(12345, _lane_activity.Uncertainty.PATH)])


@pytest.mark.skipif(os.name != "posix", reason="POSIXシェルのコマンド本文の走査を検証する")
@pytest.mark.parametrize(
    ("command", "undetermined"),
    [
        ('case "$mode" in fast) echo /x;; *) :;; esac', False),
        ("export G=\"${G:+$G }\"'core.hooksPath=/hooks'", False),
        ('rm -rf "$TARGET"/work', True),
        ("dd of=$TARGET/out", True),
        ('export TMPDIR="$TARGET/tmp"; pytest', True),
        ('X="$TARGET" pytest', True),
        ('export Q="${Q:-$TARGET/bin}"', True),
        ('export Q="${Q:+/a}"', True),
        ("X=${!X} pytest", True),
        ('export LIST=$(ls "$TARGET")', True),
    ],
)
def test_shell_body_settles_only_self_appending_assignments_and_case_words(tmp_path, monkeypatch, command, undetermined):
    prefix = tmp_path.resolve()
    body = f'export PATH={prefix / ("x" * 5410)}:"$PATH" && {command}'
    process = SimpleNamespace(
        pid=12345,
        info={"username": lane.psutil.Process().username()},
        cwd=lambda: str(prefix),
        cmdline=lambda: ["/bin/bash", "-c", body],
    )
    monkeypatch.setattr(lane.psutil, "process_iter", lambda _attrs: iter((process,)))
    unresolved: list[tuple[int, _lane_activity.Uncertainty]] = []
    list(_lane_activity._external_process_paths(unresolved=unresolved))  # pylint: disable=protected-access
    assert unresolved == ([(12345, _lane_activity.Uncertainty.SHELL)] if undetermined else [])


def test_process_activity_resolves_registered_roots_once_per_scan(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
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
    assert lane._process_activity(worktree) is None  # pylint: disable=protected-access
    assert len(preparations) == 1


@pytest.mark.parametrize(
    ("environment", "expected_timeout"),
    [
        ({"CLAUDECODE": "1", "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"}, 1740.0),
        ({"CLAUDECODE": "1", "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h", "AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, 240.0),
    ],
    ids=["main", "delegated"],
)
def test_release_deadline_keeps_delegated_cap(
    monkeypatch: pytest.MonkeyPatch, environment: dict[str, str], expected_timeout: float
) -> None:
    """資源解放の待機は、CLIの結果待機と別の関数から委譲先の短縮を含む期限を得る。

    CLIの結果待機の関数を使うと、CLIの上限の改訂で資源解放の期限が変わる。
    """
    for name in ("CLAUDECODE", "AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION", "FORCE_PROMPT_CACHING_5M"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    assert lane.get_wait_timeout("main") == expected_timeout


@pytest.mark.parametrize("entrypoint", ["delete", "cli", "residual"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.cpu_limit(
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大2.191秒。"
)
@pytest.mark.timeout(20)
async def test_lane_releases_retained_executor_through_owner_monitor(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entrypoint: str,
) -> None:
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    monkeypatch.setattr(_lane_activity, "get_wait_timeout", lambda _bucket: 5.0)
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
                timeout=15,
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
        assert f"`handoff_from`に`{retained.session_id}`" in missing.value.next_action
        pathlib.Path(record["worktree"]).mkdir(parents=True)
        resumed = await retained.resume("再開")
        assert resumed["delivery"] == "reply_started"


@pytest.mark.parametrize("operation", ["delete", "recover"])
@pytest.mark.parametrize("activity", ["external-process", "new-session"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.cpu_limit(
    4.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大2.419秒。"
)
async def test_lane_returns_independent_activity_after_owner_release_without_repeating(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    activity: str,
) -> None:
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    if operation == "recover":
        partially_integrated(record, (_LEASED_WI, "20261023-000000-002.md"))
        argv: tuple[str, ...] = ("recover", "--lane", "lane-01")
    else:
        argv = ("delete",)
    original_activity = lane._session_activity  # pylint: disable=protected-access  # noqa: SLF001
    checks = 0

    def independent_usage(path: pathlib.Path) -> str | None:
        nonlocal checks
        checks += 1
        assert checks == 1, "所有側の解放完了後も独立した使用を反復照会した"
        if activity == "new-session":
            session_registry.publish("new-user", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(path))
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
                    session_registry.publish(
                        "new-user", state=session_registry.PublicationState.RESULT_COMPLETED, cwd=str(worktree)
                    )
        code, result, stderr = await asyncio.to_thread(_invoke, capsys, *argv)
        assert code == 0, stderr
        if operation == "recover":
            assert not worktree.exists() and result["recovered"]
            assert record["branch"] in git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
        else:
            assert not worktree.exists() and result["removed"] == ["lane-01"]


@pytest.mark.cpu_limit(
    1.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大0.734秒。"
)
def test_unreadable_registration_stops_destructive_operations_with_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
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
    selected = tmp_path / "selection.yaml"
    allow_lanes(monkeypatch, 2)
    code, created, stderr = _create_in(capsys, monkeypatch, "new-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    assert created["ready"] and pathlib.Path(created["worktree"]).is_dir()
    code, discarded, _stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard")
    assert code == 1 and not discarded["removed"]
    reason = discarded["retained"][0]["reason"]
    assert str(broken.resolve()) in reason
    assert "atk agents show broken-writer" in reason and "退避または削除" in reason
    assert pathlib.Path(record["record_path"]).is_file() and pathlib.Path(record["worktree"]).is_dir()


@pytest.mark.cpu_limit(
    4.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大2.205秒。"
)
def test_readable_registration_of_another_worktree_is_excluded_from_decision(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    elsewhere = repo / ".claude/worktrees/elsewhere"
    git_repository.run_git(repo, "worktree", "add", "-b", "elsewhere", str(elsewhere))
    session_registry.publish("elsewhere-writer", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(elsewhere))
    assert not _lane_activity.running_sessions(pathlib.Path(record["worktree"]))
    code, result, stderr = _invoke(capsys, "delete")
    assert code == 0 and not result["retained"], stderr


_FAKE_SERVICE = """
import os, subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-c", "import sys;sys.stdin.read()"], cwd=os.environ["LEFTOVER_CWD"], stdin=subprocess.PIPE
)
print(child.pid, flush=True)
sys.stdin.read()
child.kill()
child.wait()
"""


def _leftover_cli(tmp_path: pathlib.Path, worktree: pathlib.Path) -> tuple[subprocess.Popen[str], int]:
    script = tmp_path / "service-root" / "agent_toolkit" / "_agents_server" / "service.py"
    script.parent.mkdir(parents=True)
    script.write_text(_FAKE_SERVICE, encoding="utf-8")
    service = subprocess.Popen(
        [sys.executable, str(script), str(tmp_path / "services"), "generation"],
        cwd=tmp_path,
        env={**os.environ, "LEFTOVER_CWD": str(worktree)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert service.stdout is not None
    return service, int(service.stdout.readline())


@pytest.mark.parametrize("ended", ["released", "running"])
def test_discard_stops_only_cli_left_by_ended_delegate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ended: str
) -> None:
    """終了済みの委譲先だけが使った作業ツリーに管理サービスの子のCLIが残れば、理由に止める操作を示し、  pyfltr: allow-comment
    `--discard`で止めて回収する。実行中のturnを持つ委譲先がいれば止めない。

    2026-12-08に、取り込みに失敗した旧CLIが旧管理サービスの子として残り、所有の移った委譲先は
    agents_serverのstopで止まらず、lane-13の回収が止まった。
    """
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    owner = session_registry.owner_process()
    assert owner is not None
    session_registry.publish(
        "ended-session",
        state=session_registry.PublicationState.RESULT_COMPLETED,
        engine="claude",
        cwd=str(worktree),
        processes=(owner,),
    )
    assert session_registry.release("ended-session", reason="retention_expired")
    if ended == "running":
        session_registry.publish(
            "running-session",
            state=session_registry.PublicationState.PENDING_RUNNING,
            engine="claude",
            cwd=str(worktree),
            processes=(owner,),
        )
    service, cli = _leftover_cli(tmp_path, worktree)
    try:
        code, held, _stderr = _invoke(capsys, "delete", "--lane", "lane-01")
        assert code == 1 and worktree.is_dir()
        reason = held["retained"][0]["reason"]
        if ended == "released":
            assert f"pid={cli}は終了済みの委譲先だけが使った作業ツリーに残った" in reason and "--discard" in reason
        code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard")
        if ended == "running":
            assert code == 1 and result["retained"] and "running-session" in result["retained"][0]["reason"]
            assert lane.psutil.pid_exists(cli) and worktree.is_dir()
        else:
            assert code == 0, stderr
            assert result["removed"] == ["lane-01"] and not worktree.exists()
            assert not lane.psutil.pid_exists(cli) or lane.psutil.Process(cli).status() == lane.psutil.STATUS_ZOMBIE
    finally:
        service.communicate(input="", timeout=30)
