"""担当の今のturnの区分（`Phase`）を、それぞれの呼び出し元がどう扱うかを1つの表で確かめる。  pyfltr: allow-comment

「終わったか」は用途ごとに受け入れる区分が違う。
どれかの呼び出し元で区分を1つでも変えると、その行が失敗する。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import pathlib
import subprocess
import types
import typing
from collections.abc import Callable

import pytest

from agent_toolkit._agents_server import (
    continuation_wait,
    progress_evidence,
    session_listing,
    wait_body_observation,
    wait_origins,
    wait_output_tracking,
)
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._atk import lane_workers, worktree_usage
from agent_toolkit._atk.loop import lane_presence, runner
from agent_toolkit._atk.managed_temp import finished_sessions
from agent_toolkit._atk.wi import lease
from agent_toolkit._common import (
    payg_budget,
    payg_spending,
    registry_index,
    session_activity,
    session_launchers,
    session_registry,
    session_release,
    session_state,
    status_reader,
)
from agent_toolkit._common.session_registry import Phase, Resolution
from agent_toolkit._hooks import commit_delegate_guard, stop, work_contract
from agent_toolkit._testing.agents_server_support import exited_process_identity

_ID = "child-session"
_AT = "2026-12-22T00:00:00+00:00"
_CASES: dict[Phase, dict[str, typing.Any]] = {
    Phase.RUNNING: {"state": Resolution.RUNNING},
    Phase.RESUMING: {"state": Resolution.RUNNING, "resume_pending": True},
    Phase.ENDED: {"state": Resolution.TERMINAL},
    Phase.INFERRED_END: {
        "state": Resolution.TERMINAL,
        "inferred_terminal": True,
        "interruption": session_registry.OWNER_PROCESSES_EXITED,
    },
    Phase.EXPIRED: {"state": Resolution.RELEASED, "released_reason": "retention_expired", "released_at": _AT},
    Phase.STOPPED: {"state": Resolution.RELEASED, "released_reason": "stopped", "released_at": _AT},
    Phase.MISSING: {"state": Resolution.MISSING},
    Phase.UNREADABLE: {"state": Resolution.UNREADABLE},
}


def _resolution(phase: Phase, cwd: pathlib.Path) -> session_registry.SessionResolution:
    info = None
    if phase not in {Phase.MISSING, Phase.UNREADABLE}:
        info = session_registry.ResumeInfo(
            "claude", str(cwd), None, None, "execute", "delegate", 1, "completed", session_updated_at=_AT
        )
    process = session_registry.owner_process()
    live = (process,) if phase is Phase.RUNNING and process is not None else ()
    return session_registry.SessionResolution(
        resume_info=info, recorded_turn_seq=1, owner_root_session_id="root", live_executors=live, **_CASES[phase]
    )


@dataclasses.dataclass(frozen=True)
class _Scene:
    root: pathlib.Path
    monkeypatch: pytest.MonkeyPatch
    resolution: session_registry.SessionResolution

    def set(self, target: object, name: str, value: object) -> None:
        self.monkeypatch.setattr(target, name, value)


type _Observe = Callable[[_Scene], object]


def _continuation(scene: _Scene) -> object:
    scene.set(continuation_wait.task_documents, "launched_task_document", lambda _prompt: scene.root)
    info = scene.resolution.resume_info
    if info is not None:
        launch = dataclasses.replace(info.launch_info, final_responses=((1, "待機中: x"),))
        changed = dataclasses.replace(scene.resolution, resume_info=dataclasses.replace(info, launch_info=launch))
        scene.set(session_registry, "resolve", lambda *_a, **_kw: changed)
    return continuation_wait._current_waiting_response(_ID, None) is not None


def _wait_target(scene: _Scene) -> object:
    released: list[str] = []
    scene.set(wait_origins.wait_status, "load_sessions", lambda _path: ([], None))
    scene.set(wait_origins.wait_targets, "read_wait_targets", lambda *_a: ({_ID}, None))
    scene.set(wait_origins.wait_targets, "release_wait_target", lambda *a: released.append(a[2]))
    scene.set(wait_origins.notice_inbox, "recipient_matches", lambda *_a, **_kw: True)
    wait_origins.target_origins(
        scene.root / "own.json", scene.root / "results", "root", "root.json", scene.root, recipient_session_id=None
    )
    return released == [_ID]


def _transferred(scene: _Scene) -> object:
    memo = wait_origins.Memo()
    grant = types.SimpleNamespace(session_id=_ID, source_root="former")
    scene.set(wait_origins.Memo, "children", lambda *_a: [grant])
    return bool(wait_origins._transfer_targets("owner", scene.root, memo))


def _first_turn_collected(scene: _Scene) -> object:
    discarded: list[set[str]] = []
    scene.set(wait_output_tracking, "_discard_collected", lambda _session, children: discarded.append(children))
    session = SessionState("parent", str(scene.root))
    session.live_child_session_ids.add(_ID)
    wait_output_tracking._discard_initial_turn_collections(session, {_ID})
    return bool(discarded)


def _assignment(scene: _Scene) -> object:
    result = progress_evidence.Assignments(complete=True)
    live: dict[str, str | None] = {_ID: "lane"} if scene.resolution.phase is Phase.RUNNING else {}
    scan = progress_evidence._AssignmentScan(result, "root", live, {}, 0.0)
    progress_evidence._assigned_session(scan, _ID, {"owner_agent_id": "main"}, scene.root)
    return "終了" if result.terminal_sessions else "稼働" if result.complete else "不明"


def _listed(scene: _Scene) -> object:
    row = session_listing._registry_row(_ID, "root", scene.resolution)
    return None if row is None else (row["status"], "released" in row)


def _payg_completion(scene: _Scene) -> object:
    ledger = object.__new__(payg_spending.Spending)
    ledger._state_root = scene.root
    return ledger._completion(_ID, "claude", "1", 0.0) is not None


def _activity(scene: _Scene) -> object:
    directory = session_registry.registry_directory(scene.root)
    directory.mkdir(parents=True)
    (directory / f"{_ID}.json").write_text("{}", encoding="utf-8")
    scan = session_activity._scan(excluded_session_ids=None, excluded_pids=None, root=scene.root, processes=())
    return "不明" if _ID in scan.uncertain_ids else _ID in scan.active


def _state_sweep(scene: _Scene) -> object:
    scene.set(session_state, "automated_session_records", lambda _root: (set(), set()))
    scene.set(registry_index, "entries", lambda _root=None: {_ID: None})
    scene.set(registry_index, "pending_session_ids", lambda _root=None: set())
    scene.set(session_state, "session_id_from_state_filename", lambda _name: _ID)
    return bool(session_state._automated_expired_states([scene.root], state_root=scene.root, protected_sessions=None))


def _temp_sweep(scene: _Scene) -> object:
    return finished_sessions.session_finished(scene.root, dict, lambda: {scene.root: _ID})


def _delegator(scene: _Scene) -> object:
    launchers = {_ID: "parent"}
    scene.set(session_launchers, "read_launcher", lambda path: launchers.get(path.stem))
    scene.set(lease, "_supervisor_state", lambda: (None, False))
    scene.set(session_activity, "recorded_root_process", lambda _id: None)
    return lease._delegator_continues(_ID)


def _delegator_through_parent(scene: _Scene) -> object:
    launchers = {_ID: "parent", "parent": "supervisor"}
    scene.set(session_launchers, "read_launcher", lambda path: launchers.get(path.stem))
    scene.set(lease, "_supervisor_state", lambda: ("supervisor", True))
    scene.set(session_activity, "recorded_root_process", lambda _id: exited_process_identity())
    return lease._delegator_continues(_ID)


def _writerless(alive: bool) -> _Observe:
    def observe(scene: _Scene) -> object:
        process = session_registry.owner_process() if alive else exited_process_identity()
        return status_reader.no_live_writer(_ID, dataclasses.replace(scene.resolution, owner_process=process), scene.root)

    return observe


def _predecessor_release(scene: _Scene) -> object:
    stopped: list[object] = []

    def stop(*args: object, **_kwargs: object) -> object:
        stopped.append(args)
        return subprocess.CompletedProcess([], 0, "", "")

    scene.set(runner.children, "atk", stop)
    try:
        runner.AgentsOperations(scene.root)._replaceable(_ID)
    except OSError:
        return False, bool(stopped)
    return True, bool(stopped)


def _lane_worker(scene: _Scene) -> object:
    lane = types.SimpleNamespace(record_path=scene.root / "lane.json")
    entry = types.SimpleNamespace(cwd=str(scene.root), pending=True, claimed=False, launcher=None)
    scene.set(lane_workers, "_lanes", list)
    scene.set(lane_workers, "lane_of", lambda *_a: lane)
    scene.set(registry_index, "entries", lambda _root=None: {_ID: entry})
    return lane_workers._running_worker(typing.cast(typing.Any, lane), ()) == _ID


def _lane_state(_scene: _Scene) -> object:
    return lane_presence.state({"worker_running": False, "delegate_sessions": [_ID]})


def _lane_collected(scene: _Scene) -> object:
    scene.set(registry_index, "result_collected", lambda *_a, **_kw: True)
    return worktree_usage._exited_and_collected(_ID, scene.root)


def _release_request(scene: _Scene) -> object:
    requested: list[object] = []
    process = types.SimpleNamespace(exists=lambda: True, payload=lambda **_kw: {})

    def request(*args: object) -> None:
        requested.append(args)
        raise TimeoutError

    scene.set(session_release, "_record", lambda *_a: ("digest", (process,)))
    scene.set(session_release.registry_requests, "write_request", request)
    with contextlib.suppress(TimeoutError):
        session_release.request_release(_ID, scene.root, deadline=0.0, state_root=scene.root)
    return bool(requested)


def _stop_bell(scene: _Scene) -> object:
    scene.set(work_contract, "owned_delegations", lambda _id: {_ID})
    try:
        return stop._has_running_delegations("own")
    except ValueError:
        return "不明"


def _commit_guard(scene: _Scene) -> object:
    directory = session_registry.registry_directory()
    directory.mkdir(parents=True)
    (directory / f"{_ID}.json").write_text(json.dumps({"launcher_session_id": "own"}), encoding="utf-8")
    finding = commit_delegate_guard.inspect(scene.root, {"CLAUDE_CODE_SESSION_ID": "own"})
    return "不明" if finding.warning else bool(finding.blocking)


_ORDER = tuple(_CASES)
# 列は RUNNING・RESUMING・ENDED・INFERRED_END・EXPIRED・STOPPED・MISSING・UNREADABLE の順。  pyfltr: allow-comment
_TABLE: dict[str, tuple[_Observe, tuple[object, ...]]] = {
    "待機: 返却済みの待機表明を続ける": (_continuation, (False, False, True, True, False, False, False, False)),
    "待機: 登録だけの対象を外す": (_wait_target, (False, False, True, True, True, True, True, False)),
    "待機: 引き取った子を待つ": (_transferred, (True, True, False, False, False, False, False, False)),
    "待機: 初回turnの回収を反映する": (_first_turn_collected, (True, False, True, True, True, True, True, False)),
    "待機: 案内済みの現在のturn": (
        lambda _s: wait_body_observation._current_turn(_ID),
        (None, None, 1, 1, None, None, None, None),
    ),
    "進捗: 割当の状態": (_assignment, ("稼働", "不明", "終了", "不明", "不明", "不明", "不明", "不明")),
    "一覧: 担当の行": (
        _listed,
        (
            ("running", False),
            ("running", False),
            ("completed", False),
            ("completed", False),
            ("completed", True),
            ("completed", True),
            None,
            None,
        ),
    ),
    "状態の投影: 稼働行の終わり": (
        lambda s: status_reader.registry_end_status(_ID, 1, s.root),
        (None, None, "completed", None, "completed", "completed", None, None),
    ),
    "状態の投影: 実行主体の消失": (
        lambda s: status_reader.owner_processes_exited(_ID, s.resolution, s.root),
        (False, False, False, True, False, False, False, False),
    ),
    "状態の投影: turnのない旧形式の行": (
        lambda s: status_reader.registry_end_status(_ID, None, s.root),
        (None, None, None, None, "completed", "completed", None, None),
    ),
    "解放: 終わった書き手": (_writerless(False), (False, False, True, True, False, False, False, False)),
    "解放: 生きている書き手": (_writerless(True), (False, False, False, True, False, False, False, False)),
    "課金: 使用量のない終了を知らせる": (
        lambda _s: payg_budget._is_terminal(_ID),
        (False, False, True, True, False, False, False, False),
    ),
    "課金: turnの終わりで精算する": (_payg_completion, (False, False, True, False, False, False, False, False)),
    "掃除: 活動中の会話": (_activity, (True, True, False, False, False, False, True, "不明")),
    "掃除: 状態ファイル": (_state_sweep, (False, False, True, True, True, True, False, False)),
    "掃除: managed-temp": (
        _temp_sweep,
        (
            (False, True),
            (False, True),
            (True, True),
            (True, True),
            (True, True),
            (True, True),
            (False, False),
            (False, False),
        ),
    ),
    "WI: 着手した担当の状態": (
        lambda _s: lease._registry_state(_ID),
        ("running", "running", "terminal", "terminal", "released", "stopped", "missing", "unreadable"),
    ),
    "WI: 続けられる委譲元": (_delegator, (True, True, None, None, None, False, None, None)),
    "WI: 終わった委譲元の先をたどる": (_delegator_through_parent, (True, True, True, True, True, True, False, None)),
    "process-loop: 前任の破棄": (
        _predecessor_release,
        (
            (False, True),
            (False, True),
            (False, True),
            (False, True),
            (False, True),
            (True, False),
            (True, False),
            (False, True),
        ),
    ),
    "レーン: 別の担当が動作中": (_lane_worker, (True, True, False, False, False, False, False, False)),
    "レーン: 担当の表示": (
        _lane_state,
        (
            lane_presence.RUNNING,
            lane_presence.RUNNING,
            lane_presence.STOPPED,
            lane_presence.STOPPED,
            lane_presence.STOPPED,
            lane_presence.STOPPED,
            lane_presence.STOPPED,
            lane_presence.UNKNOWN,
        ),
    ),
    "レーン: 回収で保持の理由から外す": (_lane_collected, (False, False, True, True, False, False, False, False)),
    "解放: 所有側へ要求する": (_release_request, (False, False, True, True, False, False, False, False)),
    "hook: 稼働中の委譲先": (_stop_bell, (True, True, False, False, False, False, False, "不明")),
    "hook: commitの前の確認": (_commit_guard, (True, True, False, False, False, False, False, "不明")),
}


@pytest.mark.parametrize("phase", _ORDER)
@pytest.mark.parametrize("caller", _TABLE)
@pytest.mark.usefixtures("agents_server_isolation")
def test_each_caller_accepts_named_phases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, caller: str, phase: Phase
) -> None:
    observe, expected = _TABLE[caller]
    resolution = _resolution(phase, tmp_path)
    assert resolution.phase is phase
    monkeypatch.setattr(session_registry, "resolve", lambda *_a, **_kw: resolution)
    assert observe(_Scene(tmp_path, monkeypatch, resolution)) == expected[_ORDER.index(phase)]
