import asyncio
import concurrent.futures
import contextlib
import errno
import io
import json
import os
import pathlib
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    commands,
    mcp_tools,
    notify,
    progress_history,
    retained_results,
    service_context,
    service_handoff,
    service_rpc,
    service_transport,
    shared_layout,
    shared_roots,
    state,
    status_file,
    wait_legacy,
    wait_output,
)
from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._common import (
    registry_index,
    runtime_environment,
    session_activity,
    session_registry,
    state_paths,
)
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.agents_server_support import _complete
from agent_toolkit._testing.agents_wait_support import _write_own_status


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch):
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0)


def test_two_successors_cannot_take_the_same_child(tmp_path):
    simultaneous = threading.Barrier(2)

    def take(successor):
        simultaneous.wait(timeout=5)
        return ownership.move(
            "child", previous="predecessor", successor=successor, source=("initial", "root.json"), root=tmp_path
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as tasks:
        grants = [grant for grant in tasks.map(take, ("successor-a", "successor-b")) if grant is not None]
    assert len(grants) == 1
    chosen = grants[0]
    assert ownership.lookup("child", tmp_path) == chosen
    assert ownership.children(chosen.owner, tmp_path) == [chosen]


def test_lookup_many_answers_like_lookup_for_each_session(tmp_path, monkeypatch):
    assert not ownership.lookup_many(["child-0"], tmp_path)
    moved = [f"child-{index}" for index in range(0, 7, 2)]
    for identifier in moved:
        assert ownership.move(identifier, previous="former", successor="next", source=("initial", "root.json"), root=tmp_path)
    monkeypatch.setattr(ownership, "_LOOKUP_CHUNK", 3)
    asked = [f"child-{index}" for index in range(8)]
    found = ownership.lookup_many(asked, tmp_path)
    assert found == {identifier: ownership.lookup(identifier, tmp_path) for identifier in moved}


def test_next_handoff_preserves_physical_parent(tmp_path):
    previous = ownership.move(
        "child",
        previous="before",
        successor="middle",
        source=("initial", "root.json"),
        root=tmp_path,
    )
    assert previous is not None
    again = ownership.move("child", previous="before", successor="middle", source=("initial", "root.json"), root=tmp_path)
    assert again == previous
    final = ownership.move(
        "child",
        previous="middle",
        successor="after",
        source=("initial", "root.json"),
        root=tmp_path,
    )
    assert final is not None
    assert final.physical_parent == "before"
    assert ownership.children("middle", tmp_path) == []
    assert ownership.children("after", tmp_path) == [final]
    ownership.refresh_statusline(tmp_path)
    saved = tmp_path / "agents-server" / "delegation-statusline.json"
    assert json.loads(saved.read_text(encoding="utf-8")) == {
        "version": 1,
        "sessions": [{"session_id": "child", "owner": "after", "source_root": "initial", "source_writer": "root.json"}],
    }
    saved.unlink()
    ownership.refresh_statusline(tmp_path)
    assert json.loads(saved.read_text(encoding="utf-8"))["sessions"][0]["owner"] == "after"


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [True, False])
async def test_partial_batch_transfer_refreshes_statusline(tmp_path, monkeypatch, conflict):
    target = {"generation": "current", "process": service_transport.process_identity(os.getpid())}
    handoff = _coordinator(tmp_path / "services" / "agents-server", target)
    children = ("first", "second")
    monkeypatch.setattr(handoff, "_require_predecessor", AsyncMock())
    monkeypatch.setattr(handoff, "_physical_parent", lambda _: "former")
    monkeypatch.setattr(handoff, "_wait_source", lambda *_: ("former", "root.json"))
    monkeypatch.setattr(registry_index, "delegation_children", lambda **_: {"former": children})

    def resolve(child, **_):
        if child == "second" and not conflict:
            raise OSError("状態を読み取れない")
        return SimpleNamespace(released_reason=None)

    monkeypatch.setattr(session_registry, "resolve", resolve)
    move = ownership.move
    monkeypatch.setattr(ownership, "move", lambda child, **request: move(child, **request) if child == "first" else None)

    error, message = (ActionableError, "所有者が並行更新されました") if conflict else (OSError, "状態を読み取れない")
    with pytest.raises(error, match=message):
        await handoff._handoff_sessions("next", Mock(), predecessor="former", identifier=None)  # pylint: disable=protected-access

    assert [row.session_id for row in ownership.children("next", tmp_path)] == ["first"]
    display = json.loads((tmp_path / "agents-server" / "delegation-statusline.json").read_text(encoding="utf-8"))
    assert display["sessions"] == [
        {"session_id": "first", "owner": "next", "source_root": "former", "source_writer": "root.json"}
    ]


def test_wait_reads_only_transferred_material_from_the_old_route(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
    old = shared_layout.status_directory("former", tmp_path)
    results = shared_layout.results_directory("former", tmp_path)
    results.mkdir(parents=True)
    notices = shared_layout.notices_directory("former", tmp_path)
    notices.mkdir()
    for identifier in ("child-notice", "other"):
        (notices / f"{identifier}.1.json").write_text(
            json.dumps(
                {"version": 1, "session_id": identifier, "sent_at": "2026-11-29T00:00:00Z", "body": f"{identifier}の通知"}
            ),
            encoding="utf-8",
        )
    for identifier in ("child-result", "sibling-result"):
        (results / f"{identifier}.json").write_text(
            json.dumps({"status": "completed", "owner_status_file": "root.json", "agent_message": f"{identifier}の結果"}),
            encoding="utf-8",
        )
    assert old.is_dir()
    for identifier in ("child-result", "child-notice"):
        assert ownership.move(identifier, previous="former", successor="next", source=("former", "root.json"), root=tmp_path)
    environment = {"CLAUDE_CODE_SESSION_ID": "next"}
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) == 0
    delivered = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {row["session_id"] for row in delivered} == {"child-result", "child-notice"}
    assert any(row.get("notices") == [{"body": "child-noticeの通知"}] for row in delivered)
    assert any(row.get("agent_message") == "child-resultの結果" for row in delivered)
    assert (notices / "other.1.json").is_file()
    assert (results / "sibling-result.json").is_file()
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) != 0
    assert not capsys.readouterr().out


def _former_arrivals(tmp_path):
    results = shared_layout.results_directory("former", tmp_path)
    results.mkdir(parents=True, exist_ok=True)
    _write_own_status(results, [{"session_id": "child"}])
    (results / "child.json").write_text(
        json.dumps({"status": "completed", "agent_message": "handoff-result"}), encoding="utf-8"
    )
    notify.save_notification(
        "handoff-notice", shared_roots.StatusFileIdentity("former", "root.json", "child"), state_root=tmp_path
    )


def _former_waits(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
    assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "former"}, state_root=tmp_path) == 0
    printed = capsys.readouterr().out
    assert printed.count("handoff-result") == printed.count("handoff-notice") == 1


def _assert_successor_receives_once(tmp_path, monkeypatch, capsys, *, former_waited):
    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
    successor = {"CLAUDE_CODE_SESSION_ID": "next"}
    assert (agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 0) is not former_waited
    delivered = capsys.readouterr().out
    assert (delivered.count("handoff-result"), delivered.count("handoff-notice")) == ((0, 0) if former_waited else (1, 1))
    assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) != 0
    assert not capsys.readouterr().out


@pytest.mark.parametrize("former_waited", (False, True))
def test_successor_receives_only_what_the_former_wait_did_not_announce(tmp_path, capsys, monkeypatch, former_waited):
    source = ("former", "root.json")
    _former_arrivals(tmp_path)
    if former_waited:
        _former_waits(tmp_path, monkeypatch, capsys)
    assert ownership.move("child", previous="former", successor="next", source=source, root=tmp_path)
    _assert_successor_receives_once(tmp_path, monkeypatch, capsys, former_waited=former_waited)


def test_successor_distinguishes_an_announced_notice_from_a_new_notice_with_the_same_body(tmp_path, capsys, monkeypatch):
    route = "former", "root.json"
    writer = shared_roots.StatusFileIdentity(*route, "child")
    _write_own_status(shared_layout.results_directory("former", tmp_path), [{"session_id": "child"}])
    notify.save_notification("同じ本文", writer, state_root=tmp_path)
    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
    assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "former"}, state_root=tmp_path) == 0
    [original] = json.loads(capsys.readouterr().out)["notices"]
    assert original["notice_id"] and "同じ本文" in original["body"]

    notify.save_notification("同じ本文", writer, state_root=tmp_path)
    assert ownership.move("child", previous="former", successor="next", source=route, root=tmp_path)

    successor = {"CLAUDE_CODE_SESSION_ID": "next"}
    assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 0
    [observed] = json.loads(capsys.readouterr().out)["notices"]
    assert observed["body"] == original["body"] and observed["notice_id"] != original["notice_id"]
    assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) != 0
    assert not capsys.readouterr().out


def test_successor_reclaims_children_only_from_an_ended_predecessor(tmp_path, monkeypatch):
    registry = session_registry.registry_directory(tmp_path)
    registry.mkdir(parents=True)
    for identifier in ("left", "right"):
        (registry / f"{identifier}.json").write_text(
            json.dumps(
                {
                    "version": 3,
                    "session_id": identifier,
                    "released_reason": "retention_expired",
                    "launcher_session_id": "former",
                    "updated_at": "2026-11-29T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
    statuses = {"former": "稼働中"}
    monkeypatch.setattr(session_activity, "root_activity", lambda key, **_: {"status": statuses.get(key, "不明")})

    def service():
        controller = service_handoff.ServiceHandoff()
        controller.directory = tmp_path / "agents-server" / "namespace"
        controller.managers = service_context.ServiceManagers(state_root=tmp_path)
        return controller

    async def scenario():
        manager = Mock()
        manager.status_owner.return_value = (None, None)
        handoff = service()._handoff_sessions  # pylint: disable=protected-access
        with pytest.raises(ActionableError, match="稼働中"):
            await handoff("middle", manager, predecessor="former", identifier=None)
        statuses.clear()
        with pytest.raises(ActionableError, match="終了を確認できません"):
            await handoff("middle", manager, predecessor="former", identifier=None)
        statuses["former"] = "終了"
        result = await handoff("middle", manager, predecessor="former", identifier="left")
        assert result == {"sessions": [{"session_id": "left", "owner": "middle"}], "skipped": []}
        handoff = service()._handoff_sessions  # pylint: disable=protected-access
        moved = await handoff("next", manager, predecessor="former", identifier="left")
        assert moved == {
            "sessions": [],
            "skipped": [{"session_id": "left", "reason": "別の会話へ移譲済み", "owner": "middle"}],
        }
        statuses["middle"] = "終了"
        left = await handoff("next", manager, predecessor="middle", identifier="left")
        right = await handoff("next", manager, predecessor="former", identifier="right")
        assert left["sessions"][0]["owner"] == right["sessions"][0]["owner"] == "next"
        assert {row.session_id for row in ownership.children("next", tmp_path)} == {"left", "right"}
        assert await handoff("next", manager, predecessor="middle", identifier="left") == left

    asyncio.run(scenario())


def test_transfer_serializes_with_an_inflight_child_operation(tmp_path):
    async def scenario():
        entered = asyncio.Event()

        async def transfer():
            entered.set()
            async with ownership.transfer_lock(tmp_path, "child"):
                assert ownership.move(
                    "child", previous="former", successor="next", source=("former", "root.json"), root=tmp_path
                )

        async with ownership.operation_lock(tmp_path, "child", force=True):
            async with ownership.operation_lock(tmp_path, "child", blocking=False):
                task = asyncio.create_task(transfer())
                await entered.wait()
                assert ownership.lookup("child", tmp_path) is None
                assert not task.done()
            assert ownership.lookup("child", tmp_path) is None
        await asyncio.wait_for(task, timeout=4)
        assert ownership.children("next", tmp_path)[0].session_id == "child"

    asyncio.run(scenario())


async def _grandchild_scenario(tmp_path, monkeypatch, capsys):
    target = {
        "generation": "current",
        "server_instance": "ownership-fixture",
        "process": service_transport.process_identity(os.getpid()),
    }
    service = _coordinator(tmp_path / "services" / "agents-server", target)
    monkeypatch.setattr(service, "_current", lambda: target)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)

    for key in ("parent", "middle"):
        writer = status_file.StatusFileWriter({}, shared_roots.StatusFileIdentity(key, "root.json", None), state_root=tmp_path)
        caller = runtime_environment.CallerContext(
            {
                "CLAUDE_CODE_SESSION_ID": key,
                "HOME": str(tmp_path),
            },
            tmp_path,
        )
        service.managers.conversations[key] = service_context.Conversation(AgentsServerManager(writer), caller)
    parent = service.managers.conversations["parent"]
    middle = service.managers.conversations["middle"]
    parent.started_children.add("middle")
    child = state.SessionState("middle", str(tmp_path), engine="codex", turn_seq=1, announced=True)
    parent.manager.sessions["middle"] = child
    middle.started_children.add("grandchild")
    grandchild = middle.manager.sessions["grandchild"] = state.SessionState(
        "grandchild", str(tmp_path), engine="codex", turn_seq=1, announced=True
    )
    delivered = []

    async def send(self, session_id, prompt, timeout=270):
        assert self is middle.manager and session_id == "grandchild" and timeout == 270
        delivered.append(prompt)
        return {"delivery": "steered", "label": "", "root_session_id": "middle"}

    monkeypatch.setattr(AgentsServerManager, "send_message", send)

    async def call(conversation, name, **arguments):
        with runtime_environment.bind(conversation.caller):
            return await service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))

    try:
        denied = await call(parent, "transfer_ownership", session_id="grandchild")
        assert denied.is_error and "turnを実行中" in str(denied.content) and "次の操作:" in str(denied.content)
        _complete(child)
        with monkeypatch.context() as failing:
            failing.setattr(ownership, "atomic_write", Mock(side_effect=OSError("表示参照を書き込めない")))
            taken = await call(parent, "transfer_ownership", session_id="grandchild")
        assert not taken.is_error and taken.structured_content["sessions"] == [{"session_id": "grandchild", "owner": "parent"}]
        assert "session_id=grandchild" in taken.structured_content["warnings"][0]
        display = tmp_path / "agents-server" / "delegation-statusline.json"
        assert not display.exists()
        own = ownership.lookup("grandchild", tmp_path)
        repaired = await call(parent, "transfer_ownership", session_id="grandchild")
        assert not repaired.is_error and "warnings" not in repaired.structured_content
        assert ownership.lookup("grandchild", tmp_path) == own
        assert json.loads(display.read_text(encoding="utf-8"))["sessions"] == [
            {"session_id": "grandchild", "owner": "parent", "source_root": "middle", "source_writer": "root.json"}
        ]
        for name, inputs in (("show", {"verbose": True}), ("send_message", {"prompt": "続行"})):
            arguments = {"session_id": "grandchild", **inputs}
            response = await call(parent, name, **arguments)
            assert not response.is_error and response.structured_content is not None
            assert response.structured_content["root_session_id"] == "parent"
            shared_roots.write_root_alias("parent", response.structured_content["root_session_id"], tmp_path)
        process = session_registry.ProcessIdentity.of(os.getpid())
        assert process is not None
        source_writer = middle.manager._status_writer
        assert source_writer is not None
        _, _, source = source_writer._projection()
        source["writer_process"] = session_registry.process_payload(process)
        other_writer = {**source, "sessions": [{"session_id": "unrelated", "status": "running"}]}
        source_dir = shared_layout.status_directory("middle", tmp_path)
        source_dir.mkdir(parents=True, exist_ok=True)
        (source_dir / "root.json").write_text(json.dumps(other_writer), encoding="utf-8")
        (source_dir / f"root-p{process.pid}.json").write_text(json.dumps(source), encoding="utf-8")
        destination_dir = shared_layout.status_directory("parent", tmp_path)
        destination_dir.mkdir(parents=True, exist_ok=True)
        (destination_dir / "root.json").write_text(json.dumps({**source, "sessions": []}), encoding="utf-8")
        monkeypatch.setattr(service.managers, "_state_root", tmp_path)
        monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
        listed = await call(parent, "list")
        assert not listed.is_error and listed.structured_content is not None
        mcp_rows = {item["session_id"]: item["status"] for item in listed.structured_content["sessions"]}
        assert mcp_rows == {"grandchild": "running", "middle": "completed"}

        env = {**parent.caller.environment, "AI_AGENT": "1"}
        parser = atk._build_parser("agents")
        args = parser.parse_args(["agents", "list"])
        assert commands.dispatch(args, environment=env) == 0
        assert {item["session_id"]: item["status"] for item in json.loads(capsys.readouterr().out)["sessions"]} == {
            "grandchild": "running"
        }
        assert commands.dispatch(parser.parse_args(["agents", "show", "grandchild"]), environment=env) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "running"
        assert progress_history.progress_coverage("parent", environment=env) == ("parent", {"grandchild": "parent"})
        (source_dir / "root.json").unlink()
        (source_dir / f"root-p{process.pid}.json").unlink()
        (destination_dir / "root.json").unlink()
        assert delivered == ["続行"]
        denied = await call(middle, "send_message", session_id="grandchild", prompt="拒否される")
        assert denied.is_error and "移譲済み" in str(denied.content) and "parent" in str(denied.content)
        assert delivered == ["続行"]

        monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
        notify.save_notification(
            "孫の通知", shared_roots.StatusFileIdentity("middle", "grandchild.json", "grandchild"), state_root=tmp_path
        )
        _complete(grandchild, message="孫の結果")
        for root, identifier, message in (("middle", "grandchild", "孫の結果"), ("parent", "middle", "直属の結果")):
            retained_results.publish_result(
                shared_layout.results_directory(root, tmp_path) / f"{identifier}.json",
                {
                    "status": "completed",
                    "turn_seq": 1,
                    "finalized_at": "2026-11-29T00:00:00+00:00",
                    "owner_status_file": "root.json",
                    "agent_message": message,
                },
            )
        capsys.readouterr()
        environment = parent.caller.environment
        shared_layout.status_directory("parent", tmp_path).mkdir(parents=True, exist_ok=True)
        assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path, root_session_id="middle") == 4
        capsys.readouterr()
        assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) == 0
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 2
        results = {result["session_id"]: result for result in map(json.loads, lines)}
        assert {key: (result["status"], result["agent_message"]) for key, result in results.items()} == {
            "grandchild": ("completed", "孫の結果"),
            "middle": ("completed", "直属の結果"),
        }
        notices = results["grandchild"]["notices"]
        assert len(notices) == 1 and "孫の通知" in notices[0]["body"]
        assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) != 0
        assert not capsys.readouterr().out
    finally:
        for item in service.managers.conversations.values():
            item.manager.sessions.clear()
            await item.manager.close()


@pytest.mark.usefixtures("agents_server_isolation")
def test_public_transfer_and_follow_up_for_a_grandchild(tmp_path, monkeypatch, capsys):
    asyncio.run(_grandchild_scenario(tmp_path, monkeypatch, capsys))


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("record_owner", ["old-instance", "other-instance"])
async def test_public_show_uses_only_the_transferred_children_record_when_move_is_required(tmp_path, monkeypatch, record_owner):
    target = {"generation": "current", "server_instance": "current-instance", "process": "1:current"}
    owner = {"generation": "old", "server_instance": "old-instance", "process": "2:old"}
    service = _coordinator(tmp_path / "services" / "agents-server", target)
    monkeypatch.setattr(service, "_current", lambda: target)
    grant = ownership.move("child", previous="parent", successor="successor", source=("parent", "root.json"), root=tmp_path)
    assert grant is not None
    for key in ("successor", "stranger"):
        caller = runtime_environment.CallerContext({"CLAUDE_CODE_SESSION_ID": key, "HOME": str(tmp_path)}, tmp_path)
        writer = status_file.StatusFileWriter({}, shared_roots.StatusFileIdentity(key, "root.json", None), state_root=tmp_path)
        service.managers.conversations[key] = service_context.Conversation(AgentsServerManager(writer), caller)
    monkeypatch.setattr(service, "_owner", AsyncMock(return_value=owner))
    resolve = Mock(
        return_value=session_registry.SessionResolution(
            session_registry.Resolution.RUNNING,
            session_registry.ResumeInfo("codex", str(tmp_path), None, None, None, "delegate", 1, "running"),
            server_instance=record_owner,
            owner_root_session_id="parent",
        )
    )
    monkeypatch.setattr(session_registry, "resolve", resolve)

    async def rpc(target, operation, arguments, **kwargs):
        assert target is owner
        if operation == "owns":
            return arguments["parent"] == "parent" and arguments["session_id"] == "child"
        if operation == "owned_call":
            return {"move_required": True}
        assert operation == "move"
        raise ConnectionRefusedError("移譲先の接続拒否")

    request = AsyncMock(side_effect=rpc)
    monkeypatch.setattr(service_rpc, "request", request)
    params = CallToolRequestParams(name="show", arguments={"session_id": "child"})
    try:
        with runtime_environment.bind(service.managers.conversations["stranger"].caller):
            assert (await service.call_tool(None, params)).is_error
        resolve.assert_not_called()
        with runtime_environment.bind(service.managers.conversations["successor"].caller):
            result = await service.call_tool(None, params)
        calls = [call.args[1] for call in request.await_args_list]
        if record_owner != owner["server_instance"]:
            assert result.is_error and calls == ["owns", "owned_call", "move"]
            assert "未配送" in result.content[0].text
        else:
            assert not result.is_error and result.structured_content is not None
            assert result.structured_content["status_source"] == "registry"
            assert result.structured_content["owner_server_instance"] == "old-instance"
            assert result.structured_content["execution_ownership"] == "move_required"
            assert result.structured_content["session_id"] == "child"
            assert calls == ["owns", "owned_call"]
        resolve.assert_called_once_with("child", state_root=tmp_path, include_recorded_at=True)
        assert ownership.lookup("child", tmp_path) == grant
    finally:
        for conversation in service.managers.conversations.values():
            await conversation.manager.close()


async def _receipt_scenario(
    tmp_path, monkeypatch, capsys, *, former_kind, former_waited, late_notice=False, legacy_stash=False, legacy_waiting=False
):
    target = {
        "generation": "current",
        "server_instance": "ownership-fixture",
        "process": service_transport.process_identity(os.getpid()),
    }
    service = _coordinator(tmp_path / "services" / "agents-server", target)
    monkeypatch.setattr(service, "_current", lambda: target)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)
    keys = ("next",) if former_kind == "ended-parent" else ("next", "former")
    for key in keys:
        writer = status_file.StatusFileWriter({}, shared_roots.StatusFileIdentity(key, "root.json", None), state_root=tmp_path)
        caller = runtime_environment.CallerContext({"CODEX_THREAD_ID": key, "HOME": str(tmp_path)}, tmp_path)
        service.managers.conversations[key] = service_context.Conversation(AgentsServerManager(writer), caller)
    if former_kind == "ended-parent":
        monkeypatch.setattr(session_activity, "root_activity", lambda key, **_: {"status": "終了"})
        registry = session_registry.registry_directory(tmp_path)
        registry.mkdir(parents=True)
        (registry / "child.json").write_text(
            json.dumps(
                {"version": 3, "session_id": "child", "launcher_session_id": "former", "updated_at": "2026-11-29T00:00:00Z"}
            ),
            encoding="utf-8",
        )
        arguments = {"predecessor_session_id": "former", "session_id": "child"}
    else:
        nxt, middle = service.managers.conversations["next"], service.managers.conversations["former"]
        nxt.started_children.add("former")
        middle_state = nxt.manager.sessions["former"] = state.SessionState(
            "former", str(tmp_path), engine="codex", turn_seq=1, announced=True
        )
        _complete(middle_state)
        middle.started_children.add("child")
        middle.manager.sessions["child"] = state.SessionState(
            "child", str(tmp_path), engine="codex", turn_seq=1, announced=True
        )
        arguments = {"session_id": "child"}
    _former_arrivals(tmp_path)
    if legacy_stash:
        _legacy_wait_took_the_result(tmp_path)
    if former_waited:
        _former_waits(tmp_path, monkeypatch, capsys)
    with runtime_environment.bind(service.managers.conversations["next"].caller):
        if former_kind == "ended-parent":
            before = ownership.lookup("child", tmp_path)
            inspection = await service.call_tool(None, CallToolRequestParams(name="list", arguments=arguments))
            assert not inspection.is_error, inspection.content
            assert inspection.structured_content["root_session_id"] == "next"
            assert inspection.structured_content["sessions"] == [{"session_id": "child", "owner": "former"}]
            assert ownership.lookup("child", tmp_path) == before
            listed = await service.call_tool(None, CallToolRequestParams(name="list", arguments={}))
            assert listed.structured_content["root_session_id"] == inspection.structured_content["root_session_id"]
        if legacy_waiting:
            await _transfer_refused_while_the_legacy_wait_holds_its_lock(service, arguments, tmp_path, monkeypatch)
        taken = await service.call_tool(None, CallToolRequestParams(name="transfer_ownership", arguments=arguments))
    assert not taken.is_error, taken.content
    assert taken.structured_content["sessions"] == [{"session_id": "child", "owner": "next"}]
    assert taken.structured_content["root_session_id"] == "next"
    display = json.loads((tmp_path / "agents-server" / "delegation-statusline.json").read_text(encoding="utf-8"))
    assert display == {
        "version": 1,
        "sessions": [{"session_id": "child", "owner": "next", "source_root": "former", "source_writer": "root.json"}],
    }
    shared_layout.status_directory("next", tmp_path).mkdir(parents=True, exist_ok=True)
    try:
        if legacy_stash:
            assert _legacy_successor_stashes(tmp_path) == {"run-legacy"}
        elif legacy_waiting:
            assert _legacy_successor_stashes(tmp_path) == {"run-late"}
            monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
            assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "next"}, state_root=tmp_path) == 0
            assert capsys.readouterr().out.count("退避した本文") == 1
        elif late_notice:
            _assert_late_notice_reaches_successor_once(tmp_path, monkeypatch, capsys)
        else:
            _assert_successor_receives_once(tmp_path, monkeypatch, capsys, former_waited=former_waited)
    finally:
        for item in service.managers.conversations.values():
            item.manager.sessions.clear()
            await item.manager.close()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("former_waited", (False, True))
@pytest.mark.parametrize("former_kind", ("ended-parent", "turn-ended-middle"))
def test_public_transfer_delivers_only_unannounced_wait_output(tmp_path, monkeypatch, capsys, former_kind, former_waited):
    asyncio.run(_receipt_scenario(tmp_path, monkeypatch, capsys, former_kind=former_kind, former_waited=former_waited))


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("former_kind", ("ended-parent", "turn-ended-middle"))
def test_current_transfer_lists_the_legacy_stash_for_a_legacy_successor(tmp_path, monkeypatch, capsys, former_kind):
    """旧版の前任の待機が結果を退避した後に新版で移譲しても、旧版の後任が所有の行から退避先を辿れる。  pyfltr: allow-comment"""
    asyncio.run(
        _receipt_scenario(tmp_path, monkeypatch, capsys, former_kind=former_kind, former_waited=False, legacy_stash=True)
    )


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("former_kind", ("ended-parent", "turn-ended-middle"))
def test_transfer_waits_out_the_legacy_predecessor_wait_and_lists_what_it_stashed(tmp_path, monkeypatch, capsys, former_kind):
    """旧版の前任の待機が待機ロックを持つ間は移譲を確定せず、その間に退避した結果も後任が受け取る。

    旧版の待機は所有を確かめた後に結果を退避するため、ロックの外で列挙すると退避先の一覧から漏れる。  pyfltr: allow-comment
    """
    asyncio.run(
        _receipt_scenario(tmp_path, monkeypatch, capsys, former_kind=former_kind, former_waited=False, legacy_waiting=True)
    )


def _middle_took_the_child(tmp_path, *, alias_root: str):
    """前任の後の中間の会話が子を引き取り、旧版の待機が共有ルートの書込主体の経路へ子の終了を退避した後に回収された状態。

    pyfltr: allow-comment
    """
    assert ownership.move("child", previous="former", successor="middle", source=("former", "root.json"), root=tmp_path)
    shared_roots.write_root_alias("middle", alias_root, tmp_path)
    shared = shared_layout.status_directory("shared-root", tmp_path)
    (shared_layout.hosts_directory("shared-root", tmp_path)).mkdir(parents=True)
    (shared_layout.hosts_directory("shared-root", tmp_path) / "middle-writer.json").write_text(
        json.dumps({"version": 1, "host_session_id": "middle"}), encoding="utf-8"
    )
    runs = shared / "wait-results" / "middle-writer.json"
    (runs / "run-b" / "results").mkdir(parents=True)
    (runs / "run-b" / "results" / "child.json").write_text(
        json.dumps({"status": "completed", "agent_message": "中間が退避した本文", "turn_seq": 1, "finalized_at": "t"}),
        encoding="utf-8",
    )
    (runs / "run-b.json").write_text(
        json.dumps({"run_id": "run-b", "targets": ["child"], "status": "running"}), encoding="utf-8"
    )


@pytest.mark.parametrize(
    "case",
    [
        "restored",
        "unresolved-route",
        "missing-root-beside-own-directory",
        "unsearchable-runs",
        "unreadable-root-alias",
        "root-alias-unreadable-once",
        "corrupt-root-alias",
    ],
)
def test_second_transfer_uses_the_wait_route_of_the_collected_middle_conversation(tmp_path, monkeypatch, case):
    """二度目の移譲は、回収済みの前任の待機の経路を待機側と同じ永続索引から復元し、確定できなければ所有を更新しない。

    経路の待機runを祖先の権限で列挙できない間も確定せず、回復後の再実行で退避先を旧版の後任へ渡す。
    前任自身の状態ディレクトリがあっても、索引を読めない・壊れている・参照先が無い時はそこへ倒さない。  pyfltr: allow-comment
    """
    _middle_took_the_child(tmp_path, alias_root="missing-root" if case == "unresolved-route" else "shared-root")
    if case in ("root-alias-unreadable-once", "corrupt-root-alias", "missing-root-beside-own-directory"):
        shared_layout.status_directory("middle", tmp_path).mkdir(parents=True)
    monkeypatch.setattr(session_activity, "root_activity", lambda key, **_: {"status": "終了"})
    controller = service_handoff.ServiceHandoff()
    controller.directory = tmp_path / "agents-server" / "namespace"
    controller.managers = service_context.ServiceManagers(state_root=tmp_path)
    manager = Mock()
    manager.status_owner.return_value = ("next", "root.json")
    before = ownership.lookup("child", tmp_path)

    async def transfer():
        return await controller._handoff_sessions("next", manager, predecessor="middle", identifier="child")  # pylint: disable=protected-access

    if case == "unresolved-route":
        with pytest.raises(ActionableError, match="待機の経路"):
            asyncio.run(transfer())
        assert ownership.lookup("child", tmp_path) == before
        return
    if case == "unsearchable-runs":
        searchable = shared_layout.status_directory("shared-root", tmp_path) / "wait-results"
        scandir, lstat = os.scandir, os.lstat

        def denied(original):
            def call(path=".", *args, **kwargs):
                if pathlib.Path(os.fsdecode(path)).is_relative_to(searchable) and pathlib.Path(os.fsdecode(path)) != searchable:
                    raise PermissionError(errno.EACCES, "Permission denied", os.fsdecode(path))
                return original(path, *args, **kwargs)

            return call

        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", denied(scandir))
            patch.setattr(os, "lstat", denied(lstat))
            with pytest.raises(ActionableError, match="列挙できない"):
                asyncio.run(transfer())
        assert ownership.lookup("child", tmp_path) == before
    if case == "unreadable-root-alias":
        aliases = shared_roots.aliases_directory(tmp_path)

        def unreadable(original):
            def call(path, *args, **kwargs):
                if isinstance(path, (str, os.PathLike)) and pathlib.Path(os.fsdecode(path)).is_relative_to(aliases):
                    raise PermissionError(errno.EACCES, "Permission denied", os.fsdecode(path))
                return original(path, *args, **kwargs)

            return call

        with monkeypatch.context() as patch:
            patch.setattr(os, "stat", unreadable(os.stat))
            patch.setattr(io, "open", unreadable(io.open))
            with pytest.raises(ActionableError, match="待機の経路"):
                asyncio.run(transfer())
        assert ownership.lookup("child", tmp_path) == before
    if case == "root-alias-unreadable-once":
        alias = shared_roots.aliases_directory(tmp_path) / "middle.json"
        denied_once: list[str] = []

        def unreadable_once(original):
            def call(path, *args, **kwargs):
                if isinstance(path, (str, os.PathLike)) and pathlib.Path(os.fsdecode(path)) == alias and not denied_once:
                    denied_once.append(os.fsdecode(path))
                    raise PermissionError(errno.EACCES, "Permission denied", os.fsdecode(path))
                return original(path, *args, **kwargs)

            return call

        with monkeypatch.context() as patch:
            patch.setattr(io, "open", unreadable_once(io.open))
            with pytest.raises(ActionableError, match="待機の経路"):
                asyncio.run(transfer())
        assert denied_once
        assert ownership.lookup("child", tmp_path) == before
    if case == "missing-root-beside-own-directory":
        shared = shared_layout.status_directory("shared-root", tmp_path)
        away = shared.with_name("shared-root.away")
        shared.rename(away)
        with pytest.raises(ActionableError, match="待機の経路"):
            asyncio.run(transfer())
        assert ownership.lookup("child", tmp_path) == before
        away.rename(shared)
    if case == "corrupt-root-alias":
        alias = shared_roots.aliases_directory(tmp_path) / "middle.json"
        intact = alias.read_bytes()
        alias.write_bytes(b"{")
        with pytest.raises(ActionableError, match="待機の経路"):
            asyncio.run(transfer())
        assert ownership.lookup("child", tmp_path) == before
        alias.write_bytes(intact)
    assert asyncio.run(transfer())["sessions"] == [{"session_id": "child", "owner": "next"}]
    assert _legacy_successor_stashes(tmp_path) == {"run-b"}


async def _transfer_refused_while_the_legacy_wait_holds_its_lock(service, arguments, tmp_path, monkeypatch):
    monkeypatch.setattr(wait_legacy, "PREDECESSOR_WAIT_LOCK_SECONDS", 0.2, raising=False)
    before = ownership.lookup("child", tmp_path)
    directory = shared_layout.status_directory("former", tmp_path)
    (directory / "wait-locks").mkdir(parents=True, exist_ok=True)
    with (directory / "wait-locks" / "root.json.lock").open("a+b") as handle:
        acquire_lock(handle, blocking=False)
        try:
            refused = await service.call_tool(None, CallToolRequestParams(name="transfer_ownership", arguments=arguments))
            assert refused.is_error and "前任の待機" in refused.content[0].text, refused.content
            assert ownership.lookup("child", tmp_path) == before
            # 旧版の前任の待機が、移譲の確定を待つ間に子の終了を待ち行列から新しい待機runへ退避する。  # pyfltr: allow-comment
            runs = directory / "wait-results" / "root.json"
            (runs / "run-late" / "results").mkdir(parents=True)
            (runs / "run-late" / "results" / "child.json").write_text(
                json.dumps({"status": "completed", "agent_message": "退避した本文", "turn_seq": 1, "finalized_at": "t"}),
                encoding="utf-8",
            )
            (runs / "run-late.json").write_text(
                json.dumps({"run_id": "run-late", "targets": ["child"], "status": "running"}), encoding="utf-8"
            )
            (shared_layout.results_directory("former", tmp_path) / "child.json").unlink()
        finally:
            release_lock(handle)


def _legacy_wait_took_the_result(tmp_path):
    """旧版の前任の待機が、子の終了を待ち行列から待機runの退避物へ移した状態を置く。  pyfltr: allow-comment"""
    directory = shared_layout.status_directory("former", tmp_path) / "wait-results" / "root.json"
    stashed = directory / "run-legacy" / "results" / "child.json"
    stashed.parent.mkdir(parents=True)
    stashed.write_text(json.dumps({"status": "completed", "turn_seq": 1, "finalized_at": "t"}), encoding="utf-8")
    (directory / "run-legacy.json").write_text(
        json.dumps({"run_id": "run-legacy", "targets": ["child"], "status": "running"}), encoding="utf-8"
    )
    unrelated = directory / "run-unrelated"
    unrelated.mkdir()
    (directory / "run-unrelated.json").write_text(
        json.dumps({"run_id": "run-unrelated", "targets": ["other"], "status": "consumed", "output": "", "exit_code": 0}),
        encoding="utf-8",
    )


def _legacy_successor_stashes(tmp_path) -> set[str]:
    """旧版の後任と同じ読み方（`SELECT *`の6列目のJSON）で、子の退避物がある待機runを辿る。  pyfltr: allow-comment"""
    path = tmp_path / "agents-server" / "sessions" / "delegation-owners.sqlite3"
    with contextlib.closing(sqlite3.connect(path)) as connection:
        rows = {row[0]: row for row in connection.execute("SELECT * FROM ownership")}
    _session, owner, _parent, _root, _writer, stashes = rows["child"]
    assert owner == "next"
    return {
        run_id
        for root, writer, run_id in json.loads(stashes)
        if (
            shared_layout.status_directory(root, tmp_path) / "wait-results" / writer / run_id / "results" / "child.json"
        ).is_file()
    }


def _assert_late_notice_reaches_successor_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
    successor = {"CLAUDE_CODE_SESSION_ID": "next"}
    identity = shared_roots.StatusFileIdentity("former", "root.json", "child")
    notify.save_notification("移譲後に届いた案内", identity, state_root=tmp_path)
    assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 0
    output = capsys.readouterr().out
    assert output.count("移譲後に届いた案内") == 1
    assert "handoff-result" not in output and "handoff-notice" not in output
    assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) != 0
    assert not capsys.readouterr().out


@pytest.mark.usefixtures("agents_server_isolation")
def test_late_notice_after_transfer_reaches_successor_once_without_redelivering_the_result(tmp_path, monkeypatch, capsys):
    asyncio.run(
        _receipt_scenario(tmp_path, monkeypatch, capsys, former_kind="ended-parent", former_waited=True, late_notice=True)
    )
