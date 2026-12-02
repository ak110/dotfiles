"""作業を残して終わったレーン担当の自動引き継ぎを、隔離した統括と管理サービスで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

# pylint: disable=protected-access
import asyncio
import json
import logging
import os
import pathlib
from typing import Any

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import lane_recovery, mcp_tools, service_transport, session_handoff, state
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._atk import config, lane_activity, lane_records
from agent_toolkit._atk.wi import process_loop_log
from agent_toolkit._common import runtime_environment, session_registry, state_paths
from agent_toolkit._git import command as git_command
from agent_toolkit._testing.agents_server_support import _complete, _manager_with_fake
from agent_toolkit._testing.git_repository import init_repository

ROOT = "root-loop"


def _lane_prompt(lane: str, record: pathlib.Path, selection: pathlib.Path, handoff: pathlib.Path) -> str:
    return (
        "レーンの作業\n入力:\n"
        "担当種別: レーン担当\n"
        f"レーン識別子: {lane}\n"
        f"所有登録: {record}\n"
        f"選定結果の出力先ファイル: {selection}\n"
        f"引き継ぎ記録先: {handoff}\n"
    )


def _environment(tmp_path: pathlib.Path) -> dict[str, str]:
    return {
        "CODEX_THREAD_ID": ROOT,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": ROOT,
    }


def _publish_root(cwd: pathlib.Path, *, model_type: str = "cli") -> None:
    owner = session_registry.owner_process()
    assert owner is not None
    session_registry.publish(
        ROOT,
        state=session_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd=str(cwd),
        model_type=model_type,
        claude_role="orchestrator",
        processes=(owner,),
    )


def _session(**fields: Any) -> state.SessionState:
    session = state.SessionState("lane-session", "/tmp", engine="codex", task_role="exec.subagent.md")
    session.model_output_observed = True
    message = fields.pop("message", "")
    error = fields.pop("error", None)
    status = fields.pop("status", "completed")
    session.agent_message, session.error = message, error
    session.record_turn_completed()
    session.status = status
    for key, value in fields.items():
        setattr(session, key, value)
    return session


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        pytest.param({"message": ""}, "空の結果", id="empty-completion"),
        pytest.param({"message": "実装完了\n結果: 実装した"}, "未完の工程を残した完了", id="completion-before-review"),
        pytest.param(
            {"status": "failed", "error": {"codexErrorInfo": "internalServerError", "message": "x"}},
            "実行エラー",
            id="execution-error",
        ),
        pytest.param(
            {"status": "failed", "error": {"message": "Codex App Server stopped: exit"}}, "実行エラー", id="server-stopped"
        ),
        pytest.param(
            {"status": "failed", "error": {"stopReason": "precompactHook", "message": "x"}},
            "圧縮前フックによる停止",
            id="precompact-hook",
        ),
        pytest.param({"status": "failed", "error": {"stopReason": "compaction"}}, "圧縮中の停止", id="compaction"),
        pytest.param({"status": "failed", "error": {"stopReason": "unknown"}}, None, id="unknown-cause"),
        pytest.param({"status": "failed", "error": None}, None, id="no-error"),
        pytest.param({"status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}}, None, id="usage-limit"),
        pytest.param({"status": "failed", "error": {"apiErrorStatus": 529}}, None, id="overloaded"),
        pytest.param({"status": "failed", "error": {"apiErrorStatus": 500}}, "実行エラー", id="api-500"),
        pytest.param({"message": "統合準備完了\nレビューHEAD: abc"}, None, id="integration-ready"),
        pytest.param({"message": "計画検査完了\n結果: 待つ"}, None, id="plan-checked"),
        pytest.param({"message": "計画作成完了"}, None, id="plan-created"),
        pytest.param({"message": "計画なし準備完了"}, None, id="no-plan-ready"),
        pytest.param({"message": "待機中: child-1"}, None, id="live-wait"),
        pytest.param(
            {"message": "続行できない区分: user_decision\n続行できない理由: ユーザーの判断"}, None, id="cannot-continue"
        ),
        pytest.param({"message": "", "interrupt_requested": True}, None, id="requested-interrupt"),
        pytest.param({"message": "", "status": "interrupted"}, None, id="interrupted"),
        pytest.param({"message": "", "model_output_observed": False}, None, id="never-started"),
        pytest.param({"message": "", "task_role": "exec-review.subagent.md"}, None, id="other-role"),
    ],
)
def test_candidate_distinguishes_unfinished_ends_from_legitimate_stops(fields: dict[str, Any], expected: str | None) -> None:
    assert lane_recovery.candidate(_session(**fields)) == expected


def test_candidate_ignores_a_session_whose_turn_is_still_running() -> None:
    session = state.SessionState("lane-session", "/tmp", engine="codex", task_role="exec.subagent.md", status="running")
    session.model_output_observed = True
    assert lane_recovery.candidate(session) is None


def test_handoff_depth_follows_predecessors_without_looping() -> None:
    sessions = {name: state.SessionState(name, "/tmp") for name in ("a", "b", "c")}
    sessions["b"].handoff_predecessor = "a"
    sessions["c"].handoff_predecessor = "b"
    sessions["a"].handoff_predecessor = "c"
    assert lane_recovery.handoff_depth(sessions["c"], sessions) == 2


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("running-cli", ROOT),
        ("orchestrate-type", None),
        ("missing", None),
        ("aborted", None),
        ("no-marker", None),
        ("descendant", ROOT),
        ("unrelated", None),
    ],
)
def test_active_root_requires_a_running_process_loop_orchestrator(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str, expected: str | None
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    environment = _environment(tmp_path)
    if case != "missing":
        _publish_root(tmp_path, model_type="orchestrate" if case == "orchestrate-type" else "cli")
    if case == "aborted":
        process_loop_log.abort_path().parent.mkdir(parents=True, exist_ok=True)
        process_loop_log.abort_path().write_text("", encoding="utf-8")
    if case == "no-marker":
        environment.pop("AGENT_TOOLKIT_PROCESS_LOOP_SESSION")
    owner = ROOT
    if case in {"descendant", "unrelated"}:
        owner = "child"
        registry = session_registry.registry_directory(tmp_path)
        registry.mkdir(parents=True, exist_ok=True)
        launcher = ROOT if case == "descendant" else "elsewhere"
        (registry / "child.json").write_text(json.dumps({"launcher_session_id": launcher}), encoding="utf-8")
    assert lane_recovery.active_root(owner, environment, tmp_path) == expected


class _Lanes:
    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.selection = tmp_path / "pick-wi.yaml"
        self.selection.write_text("", encoding="utf-8")
        self.selections: dict[str, dict[str, Any]] = {}
        self.writers: dict[pathlib.Path, list[Any]] = {}
        self.processes: dict[pathlib.Path, str | None] = {}
        monkeypatch.setattr(lane_records, "read_selection", lambda record: self.selections.get(record["lane"]))
        monkeypatch.setattr(lane_activity, "unowned_writers", lambda trees, _excluded: self.writers.get(trees[0], []))
        monkeypatch.setattr(lane_activity, "process_activity", lambda worktree: self.processes.get(worktree))

    def add(self, lane: str, *, processed: bool = False, finalized: bool = False) -> tuple[pathlib.Path, str]:
        worktree = self.tmp_path / "worktrees" / lane
        worktree.mkdir(parents=True)
        record = self.tmp_path / "lanes" / f"{ROOT}-dotfiles" / f"{lane}.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(
            json.dumps(
                {
                    "lane": lane,
                    "worktree": str(worktree),
                    "selection_file": str(self.selection),
                    "ready": True,
                    "teardown_done": False,
                    "integration": {"phase": "finalized"} if finalized else None,
                }
            ),
            encoding="utf-8",
        )
        self.selections[lane] = {"lane_wis": ["a.md"], "processed_wis": ["a.md"] if processed else [], "integrated": processed}
        handoff = self.tmp_path / f"handoff-{lane}.md"
        handoff.write_text(f"{lane}の検証済みの成果と、最初の未完工程", encoding="utf-8")
        return worktree, _lane_prompt(lane, record, self.selection, handoff)


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("remaining", True),
        ("all-integrated", False),
        ("finalized", False),
        ("live-writer", False),
        ("other-root", False),
        ("not-lane", False),
        ("new-turn", False),
        ("unreadable-record", False),
    ],
)
def test_recoverable_assignment_checks_assignment_progress_and_writers(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str, expected: bool
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    _publish_root(tmp_path)
    lanes = _Lanes(tmp_path, monkeypatch)
    worktree, prompt = lanes.add("lane-01", processed=case == "all-integrated", finalized=case == "finalized")
    if case == "live-writer":
        lanes.writers[worktree] = [object()]
    if case == "not-lane":
        prompt = prompt.replace("担当種別: レーン担当", "担当種別: 実装担当")
    if case == "unreadable-record":
        (tmp_path / "lanes" / f"{ROOT}-dotfiles" / "lane-01.json").write_text("{", encoding="utf-8")
    session = _session(message="")
    session.cwd = str(worktree)
    session.prompt = prompt
    request = lane_recovery.Recovery(
        "other" if case == "other-root" else ROOT, session.session_id, session.turn_seq, "空の結果"
    )
    if case == "new-turn":
        session.turn_seq += 1
    assert lane_recovery.recoverable_assignment(session, request, ROOT, _environment(tmp_path), tmp_path) is expected
    lanes.processes[worktree] = "外部プロセスが使用中: pid=1"
    assert not lane_recovery.recoverable_assignment(
        session, request, ROOT, _environment(tmp_path), tmp_path, after_release=True
    )


async def _service(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, manager: Any) -> Any:
    # 隔離環境に会話の原本は無いため、`handoff_record_only`と同じく起動記録から本文を作る。  pyfltr: allow-comment
    prepare = session_handoff.prepare_prompt
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda session, **_kwargs: prepare(session, record_only=True))
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "fake", "high")])
    target = {
        "generation": "current",
        "server_instance": "isolated",
        "process": service_transport.process_identity(os.getpid()),
    }
    service = _coordinator(tmp_path / "services" / "agents-server", target)
    monkeypatch.setattr(service, "_current", lambda: target)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)
    caller = runtime_environment.CallerContext(_environment(tmp_path), tmp_path)
    service.managers.conversations[ROOT] = Conversation(manager, caller)
    return service, caller


async def _start_lane(
    service: Any, caller: Any, manager: Any, lanes: _Lanes, lane: str, **record: bool
) -> tuple[pathlib.Path, state.SessionState]:
    worktree, prompt = lanes.add(lane, **record)
    with runtime_environment.bind(caller):
        started = await service.call_tool(
            None, CallToolRequestParams(name="start", arguments={"mode": "explore", "prompt": prompt, "cwd": str(worktree)})
        )
    assert not started.is_error, started.content
    session = manager.sessions[started.structured_content["session_id"]]
    session.prompt, session.task_role, session.model_output_observed = prompt, "exec.subagent.md", True
    return worktree, session


# レーンの終わり方: (返却本文, error, 状態, 後任を起動するか)  pyfltr: allow-comment
_LANE_ENDS = {
    "lane-01": ("", {"codexErrorInfo": "internalServerError", "message": "内部エラー"}, "failed", True),
    "lane-02": ("", None, "completed", True),
    "lane-03": ("実装完了\n結果: レビュー前に終えた", None, "completed", True),
    "lane-04": ("状態: completed", None, "completed", True),
    "lane-05": ("統合完了", None, "completed", False),
    "lane-06": ("統合準備完了\nレビューHEAD: abc", None, "completed", False),
    "lane-07": ("待機中: child", None, "completed", False),
    "lane-08": ("続行できない区分: user_decision\n続行できない理由: ユーザーの判断", None, "completed", False),
    "lane-09": ("", None, "interrupted", False),
    "lane-10": ("", {"stopReason": "unknown", "message": "理由不明"}, "failed", False),
    "lane-11": ("", None, "running", False),
}


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_process_loop_starts_one_successor_for_each_unfinished_lane_without_reading_results(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """統括が待機の表示を読まなくても、未完のレーンだけに後任が1件ずつ起動し、引き継ぎ記録から続ける。  pyfltr: allow-comment"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    _publish_root(tmp_path)
    lanes = _Lanes(tmp_path, monkeypatch)
    async with _manager_with_fake("claude") as (manager, backend):
        service, caller = await _service(tmp_path, monkeypatch, manager)
        predecessors: dict[str, str] = {}
        for lane, (message, error, status, _expected) in _LANE_ENDS.items():
            _worktree, session = await _start_lane(
                service, caller, manager, lanes, lane, processed=lane == "lane-05", finalized=lane == "lane-05"
            )
            if status != "running":
                _complete(session, message=message, error=error)
                session.status = status
            predecessors[lane] = session.session_id
        launches = len(backend.start_calls)

        await asyncio.gather(service._recover_stopped_lanes(), service._recover_stopped_lanes())
        await service._recover_stopped_lanes()

        expected = {predecessors[lane] for lane, (*_rest, wanted) in _LANE_ENDS.items() if wanted}
        root = service.managers.conversations[ROOT]
        assert set(root.handoff_successors) == expected
        assert len(backend.start_calls) - launches == len(expected)
        for lane, (*_rest, wanted) in _LANE_ENDS.items():
            successor = root.handoff_successors.get(predecessors[lane])
            assert (successor is not None) is wanted, lane
            if wanted:
                assert manager.sessions[successor].handoff_predecessor == predecessors[lane]
                assert successor in root.started_children
        assert any("handoff-lane-01.md" in prompt for prompt in backend.prompts[launches:])

        with runtime_environment.bind(caller):
            again = await service.call_tool(
                None, CallToolRequestParams(name="start", arguments={"handoff_from": predecessors["lane-01"]})
            )
        assert again.is_error
        assert len(backend.start_calls) - launches == len(expected)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "head", "processed", "unobserved"])
async def test_automatic_successor_recovers_only_after_progress_or_missing_evidence(tmp_path, monkeypatch, caplog, change):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    _publish_root(tmp_path)
    lanes = _Lanes(tmp_path, monkeypatch)
    async with _manager_with_fake("claude") as (manager, backend):
        service, caller = await _service(tmp_path, monkeypatch, manager)
        worktree, first = await _start_lane(service, caller, manager, lanes, "lane-01")
        if change != "unobserved":
            init_repository(worktree, commit_message="自動後任の起動基点")
        selections = lanes.selections["lane-01"]
        selections["lane_wis"].append("b.md")
        _complete(first, message="状態: completed")
        launches = len(backend.start_calls)
        with caplog.at_level(logging.INFO):
            await service._recover_stopped_lanes()
            root = service.managers.conversations[ROOT]
            successor = manager.sessions[root.handoff_successors[first.session_id]]
            successor.task_role, successor.prompt, successor.model_output_observed = first.task_role, first.prompt, True
            recorded = await service.start_requests.read_handoff(ROOT, first.session_id)
            assert recorded is not None
            assert ("automatic_progress" in recorded) == (change != "unobserved")
            if change == "head":
                git_command.run(["commit", "--allow-empty", "-m", "進捗"], cwd=worktree, check=True, capture_output=True)
            if change == "processed":
                selections["processed_wis"].append("a.md")
            _complete(successor, message="状態: completed")
            await service._recover_stopped_lanes()
        assert ("cause=no_progress" in caplog.text) == (change == "none")
        assert (successor.session_id in root.handoff_successors) == (change != "none")
        assert len(backend.start_calls) - launches == (1 if change == "none" else 2)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["manual-first", "automatic-first"])
async def test_manual_and_automatic_handoff_of_the_same_predecessor_start_one_successor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    _publish_root(tmp_path)
    lanes = _Lanes(tmp_path, monkeypatch)
    async with _manager_with_fake("claude") as (manager, backend):
        service, caller = await _service(tmp_path, monkeypatch, manager)
        worktree, session = await _start_lane(service, caller, manager, lanes, "lane-01")
        _complete(session, message="")
        launches = len(backend.start_calls)

        async def manual() -> Any:
            with runtime_environment.bind(caller):
                return await service.call_tool(
                    None, CallToolRequestParams(name="start", arguments={"handoff_from": session.session_id})
                )

        operations = [manual(), service._recover_stopped_lanes()]
        if order == "automatic-first":
            operations.reverse()
        outcomes = await asyncio.gather(*operations)
        await service._recover_stopped_lanes()
        manual_result = outcomes[0] if order == "manual-first" else outcomes[1]
        # 自動の起動が先に受け付けられた場合、手動の起動は既存の後任を示して拒否される。  pyfltr: allow-comment
        assert not manual_result.is_error or "引き継ぎ済み" in manual_result.content[0].text

        assert len(backend.start_calls) - launches == 1
        assert session.session_id in service.managers.conversations[ROOT].handoff_successors


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["process-left-after-release", "unknown-outcome", "reply-before-start"])
async def test_prelaunch_failure_or_unknown_outcome_does_not_duplicate_and_keeps_predecessor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """起動前の失敗、応答不明、新しいturnとの順序違いで後任を重ねず、前任の成果と再開の手段を保つ。  pyfltr: allow-comment"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    _publish_root(tmp_path)
    lanes = _Lanes(tmp_path, monkeypatch)
    async with _manager_with_fake("claude") as (manager, backend):
        service, caller = await _service(tmp_path, monkeypatch, manager)
        worktree, session = await _start_lane(service, caller, manager, lanes, "lane-01")
        _complete(session, message="")
        launches = len(backend.start_calls)
        if failure == "process-left-after-release":
            # 前任の解放後も作業ツリーを使うプロセスが残る（未回収の実行）。  pyfltr: allow-comment
            lanes.processes[worktree] = "外部プロセスが使用中: pid=1"
        elif failure == "unknown-outcome":
            await service.start_requests.update_handoff(
                session.session_id, {"owner": ROOT, "state": "unknown", "cwd": str(worktree)}
            )
        else:
            original = lane_recovery.recoverable_assignment

            def replied_meanwhile(target: state.SessionState, *args: Any, **kwargs: Any) -> bool:
                allowed = original(target, *args, **kwargs)
                target.turn_seq += 1  # 判定の直後に統括の追送で新しいturnが始まった。  pyfltr: allow-comment
                return allowed

            monkeypatch.setattr(lane_recovery, "recoverable_assignment", replied_meanwhile)

        await service._recover_stopped_lanes()
        await service._recover_stopped_lanes()

        assert len(backend.start_calls) == launches
        assert session.session_id not in service.managers.conversations[ROOT].handoff_successors
        assert manager.sessions[session.session_id] is session
        if failure == "process-left-after-release":
            record = await service.start_requests.read_handoff(ROOT, session.session_id)
            assert record is not None and record["state"] == "failed"
            lanes.processes.clear()
            with runtime_environment.bind(caller):
                shown = await service.call_tool(
                    None, CallToolRequestParams(name="show", arguments={"session_id": session.session_id})
                )
                request_id = shown.structured_content["handoff_request_id"]
                retried = await service.call_tool(
                    None,
                    CallToolRequestParams(
                        name="start",
                        arguments={"handoff_from": session.session_id, "handoff_retry_failed": request_id},
                    ),
                )
            assert not retried.is_error, retried.content
            assert len(backend.start_calls) == launches + 1
