import asyncio
import concurrent.futures
import dataclasses
import json
import threading
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import (
    agents_wait,
    direct,
    legacy_service,
    notify,
    service_handoff,
    service_start_requests,
    shared_layout,
    shared_roots,
    wait_output,
)
from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server.caller_conversation import CallerConversation
from agent_toolkit._common import (
    registry_index,
    runtime_environment,
    session_activity,
    session_registry,
    state_paths,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import legacy_registry, legacy_status_files
from agent_toolkit._testing.agents_wait_support import _write_own_status


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch):
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0)


def _handoff(state_root):
    directory = state_root / "agents-server" / "namespace"
    return service_handoff.ServiceHandoff(directory, service_start_requests.StartRequests(directory, "process"))


def test_two_successors_cannot_take_the_same_child(tmp_path):
    simultaneous = threading.Barrier(2)

    def take(successor):
        simultaneous.wait()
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
    handoff = _handoff(tmp_path)
    children = ("first", "second")
    monkeypatch.setattr(handoff, "_require_predecessor", AsyncMock())
    monkeypatch.setattr(handoff, "_physical_parent", lambda _: "former")
    monkeypatch.setattr(handoff, "_wait_source", lambda *_: ("former", "root.json"))
    monkeypatch.setattr(registry_index, "delegation_children", lambda **_: {"former": children})

    def resolve(child, **_):
        if child == "second" and not conflict:
            raise OSError("状態を読み取れない")
        return session_registry.SessionResolution(session_registry.Resolution.RUNNING)

    monkeypatch.setattr(session_registry, "resolve", resolve)
    move = ownership.move
    monkeypatch.setattr(ownership, "move", lambda child, **request: move(child, **request) if child == "first" else None)

    error, message = (ActionableError, "所有者が並行更新されました") if conflict else (OSError, "状態を読み取れない")
    with pytest.raises(error, match=message):
        await handoff._handoff_sessions("next", Mock(), predecessor="former", identifier=None)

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

    async def scenario():
        manager = CallerConversation(shared_roots.StatusFileIdentity("middle", "root.json", None), {})
        handoff = _handoff(tmp_path)._handoff_sessions
        with pytest.raises(ActionableError, match="稼働中"):
            await handoff("middle", manager, predecessor="former", identifier=None)
        statuses.clear()
        with pytest.raises(ActionableError, match="終了を確認できません"):
            await handoff("middle", manager, predecessor="former", identifier=None)
        statuses["former"] = "終了"
        result = await handoff("middle", manager, predecessor="former", identifier="left")
        assert result["sessions"] == [{"session_id": "left", "owner": "middle"}] and not result["skipped"]
        handoff = _handoff(tmp_path)._handoff_sessions
        moved = await handoff("next", manager, predecessor="former", identifier="left")
        assert moved == {
            "root_session_id": "middle",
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


@pytest.mark.parametrize("caller", ["supervisor", "third"])
def test_orchestrator_rotation_takes_every_retired_generation_children_once(tmp_path, capsys, monkeypatch, caller):
    """2026-12-22、2世代前が起動した担当の終了が、直前の世代だけの引き取りから漏れた。  pyfltr: allow-comment"""
    directory = tmp_path / "process-loop" / "supervisor"
    directory.mkdir(parents=True)
    generations = [{"session_id": name} for name in ("first", "second", "third")]
    (directory / "state.json").write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrator": "third", "orchestrators": generations}), encoding="utf-8"
    )
    registry = session_registry.registry_directory(tmp_path)
    registry.mkdir(parents=True)
    launchers = {"ended": "first", "running": "first", "handled": "first", "recent": "second", "current": "third"}
    for identifier, launcher in launchers.items():
        payload = {
            "version": 3,
            "session_id": identifier,
            "launcher_session_id": launcher,
            "released_reason": "retention_expired",
            "owner_root_session_id": "supervisor",
            "updated_at": "2026-12-22T01:00:00Z",
        }
        (registry / f"{identifier}.json").write_text(json.dumps(payload), encoding="utf-8")
    results = shared_layout.results_directory("supervisor", tmp_path)
    results.mkdir(parents=True)
    for identifier in ("ended", "recent", "current"):
        result = {
            "status": "completed",
            "turn_seq": 1,
            "finalized_at": "2026-12-22T01:37:30Z",
            "agent_message": f"{identifier}の成果",
            "owner_status_file": f"{launchers[identifier]}.json",
        }
        (results / f"{identifier}.json").write_text(json.dumps(result), encoding="utf-8")
    original = session_registry.resolve

    def resolve(identifier, **options):
        record = original(identifier, **options)
        return dataclasses.replace(record, state=session_registry.Resolution.RUNNING) if identifier == "running" else record

    monkeypatch.setattr(session_registry, "resolve", resolve)
    monkeypatch.setattr(session_activity, "root_activity", lambda key, **_: {"status": "不明"})
    controller = _handoff(tmp_path)
    manager = Mock()
    manager.status_owner.return_value = ("supervisor", "supervisor.json")

    taken = asyncio.run(controller._handoff_sessions(caller, manager, predecessor="second", identifier=None))

    assert {row["session_id"]: row["owner"] for row in taken["sessions"]} == dict.fromkeys(
        ("ended", "recent", "running"), "supervisor"
    )
    assert ownership.lookup("handled", tmp_path) is None and ownership.lookup("current", tmp_path) is None
    environment = {"CLAUDE_CODE_SESSION_ID": "supervisor"}
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert sorted(row["session_id"] for row in rows if row.get("status") == "completed") == ["ended", "recent"]
    again = asyncio.run(controller._handoff_sessions(caller, manager, predecessor="second", identifier=None))
    assert [row["session_id"] for row in again["sessions"]] == ["running"], "処置済みの担当は引き取り直さない"


def test_retired_orchestrator_still_running_blocks_the_transfer(tmp_path, monkeypatch):
    directory = tmp_path / "process-loop" / "supervisor"
    directory.mkdir(parents=True)
    generations = [{"session_id": name} for name in ("second", "third")]
    (directory / "state.json").write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrator": "third", "orchestrators": generations}), encoding="utf-8"
    )
    monkeypatch.setattr(session_activity, "root_activity", lambda key, **_: {"status": "稼働中"})
    controller = _handoff(tmp_path)
    with pytest.raises(ActionableError, match="稼働中"):
        asyncio.run(controller._handoff_sessions("supervisor", Mock(), predecessor="second", identifier=None))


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
        await task
        assert ownership.children("next", tmp_path)[0].session_id == "child"

    asyncio.run(scenario())


async def _call(caller, name, tmp_path, **arguments):
    """1つのMCP接続から、ツールを1回呼ぶ。  pyfltr: allow-comment"""
    tools = direct.Tools(runtime_environment.CallerContext({"CLAUDE_CODE_SESSION_ID": caller, "HOME": str(tmp_path)}, tmp_path))
    try:
        return await tools.call(None, CallToolRequestParams(name=name, arguments=arguments))
    finally:
        await tools.close()


@pytest.fixture(name="old_agents")
def _old_agents(monkeypatch, tmp_path):
    """更新の前に始めた担当だけがあり、それを持つ管理サービスは動いていない。  pyfltr: allow-comment"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(legacy_service, "targets", lambda _caller, _session_id: [])
    monkeypatch.setattr(legacy_service, "directory", lambda _caller: tmp_path / "services" / "agents-server")

    def publish(identifier, launcher, status):
        legacy_registry.publish(
            identifier,
            state=legacy_registry.PublicationState.from_status(status, result_available=status != "running"),
            cwd=str(tmp_path),
            turn_seq=1,
            launcher_session_id=launcher,
            owner_root_session_id=launcher,
            state_root=tmp_path,
        )

    return publish


@pytest.mark.asyncio
async def test_public_transfer_of_a_grandchild(tmp_path, monkeypatch, capsys, old_agents):
    old_agents("middle", "parent", "running")
    old_agents("grandchild", "middle", "running")
    denied = await _call("parent", "transfer_ownership", tmp_path, session_id="grandchild")
    assert denied.is_error and "turnを実行中" in str(denied.content) and "次の操作:" in str(denied.content)
    old_agents("middle", "parent", "completed")
    with monkeypatch.context() as failing:
        failing.setattr(ownership, "atomic_write", Mock(side_effect=OSError("表示参照を書き込めない")))
        taken = await _call("parent", "transfer_ownership", tmp_path, session_id="grandchild")
    assert not taken.is_error, taken.content
    assert taken.structured_content["sessions"] == [{"session_id": "grandchild", "owner": "parent"}]
    assert "session_id=grandchild" in taken.structured_content["warnings"][0]
    display = tmp_path / "agents-server" / "delegation-statusline.json"
    assert not display.exists()
    own = ownership.lookup("grandchild", tmp_path)
    repaired = await _call("parent", "transfer_ownership", tmp_path, session_id="grandchild")
    assert not repaired.is_error and "warnings" not in repaired.structured_content
    assert ownership.lookup("grandchild", tmp_path) == own
    assert json.loads(display.read_text(encoding="utf-8"))["sessions"] == [
        {"session_id": "grandchild", "owner": "parent", "source_root": "middle", "source_writer": "root.json"}
    ]

    _write_own_status(shared_layout.results_directory("parent", tmp_path), [])
    row = {"session_id": "grandchild", "status": "running", "owner_status_file": "root.json"}
    _write_own_status(shared_layout.results_directory("middle", tmp_path), [row])
    listed = await _call("parent", "list", tmp_path)
    assert [item["session_id"] for item in listed.structured_content["sessions"]] == ["grandchild"]
    shown = await _call("parent", "show", tmp_path, session_id="grandchild")
    assert not shown.is_error and shown.structured_content["session_id"] == "grandchild"
    for root in ("parent", "middle"):
        (shared_layout.status_directory(root, tmp_path) / "root.json").unlink()

    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
    notify.save_notification(
        "孫の通知", shared_roots.StatusFileIdentity("middle", "grandchild.json", "grandchild"), state_root=tmp_path
    )
    for root, identifier, message in (("middle", "grandchild", "孫の結果"), ("parent", "middle", "直属の結果")):
        legacy_status_files.publish_result(
            shared_layout.results_directory(root, tmp_path) / f"{identifier}.json",
            {
                "status": "completed",
                "turn_seq": 1,
                "finalized_at": "2026-11-29T00:00:00+00:00",
                "owner_status_file": "root.json",
                "agent_message": message,
            },
        )
    environment = {"CLAUDE_CODE_SESSION_ID": "parent"}
    shared_layout.status_directory("parent", tmp_path).mkdir(parents=True, exist_ok=True)
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path, root_session_id="middle") == 4
    capsys.readouterr()
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) == 0
    results = {result["session_id"]: result for result in map(json.loads, capsys.readouterr().out.splitlines())}
    assert {key: (result["status"], result["agent_message"]) for key, result in results.items()} == {
        "grandchild": ("completed", "孫の結果"),
        "middle": ("completed", "直属の結果"),
    }
    notices = results["grandchild"]["notices"]
    assert len(notices) == 1 and "孫の通知" in notices[0]["body"]
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) != 0
    assert "agent_message" not in capsys.readouterr().out


async def _receipt_scenario(tmp_path, monkeypatch, capsys, publish, *, former_kind, former_waited, late_notice=False):
    publish("child", "former", "completed")
    if former_kind == "ended-parent":
        monkeypatch.setattr(session_activity, "root_activity", lambda key, **_: {"status": "終了"})
        arguments = {"predecessor_session_id": "former"}
    else:
        publish("former", "next", "completed")
        arguments = {"session_id": "child"}
    _former_arrivals(tmp_path)
    if former_waited:
        _former_waits(tmp_path, monkeypatch, capsys)
    if former_kind == "ended-parent":
        inspection = await _call("next", "list", tmp_path, **arguments)
        assert not inspection.is_error, inspection.content
        assert inspection.structured_content["root_session_id"] == "next"
        assert inspection.structured_content["sessions"] == [{"session_id": "child", "owner": "former"}]
        assert ownership.lookup("child", tmp_path) is None
    taken = await _call("next", "transfer_ownership", tmp_path, **arguments)
    assert not taken.is_error, taken.content
    assert taken.structured_content["sessions"] == [{"session_id": "child", "owner": "next"}]
    assert taken.structured_content["root_session_id"] == "next"
    display = json.loads((tmp_path / "agents-server" / "delegation-statusline.json").read_text(encoding="utf-8"))
    assert display == {
        "version": 1,
        "sessions": [{"session_id": "child", "owner": "next", "source_root": "former", "source_writer": "root.json"}],
    }
    shared_layout.status_directory("next", tmp_path).mkdir(parents=True, exist_ok=True)
    if late_notice:
        _assert_late_notice_reaches_successor_once(tmp_path, monkeypatch, capsys)
    else:
        _assert_successor_receives_once(tmp_path, monkeypatch, capsys, former_waited=former_waited)


@pytest.mark.parametrize("former_waited", (False, True))
@pytest.mark.parametrize("former_kind", ("ended-parent", "turn-ended-middle"))
def test_public_transfer_delivers_only_unannounced_wait_output(
    tmp_path, monkeypatch, capsys, old_agents, former_kind, former_waited
):
    asyncio.run(
        _receipt_scenario(tmp_path, monkeypatch, capsys, old_agents, former_kind=former_kind, former_waited=former_waited)
    )


def test_second_transfer_of_a_collected_middle_keeps_the_first_wait_route(tmp_path, monkeypatch):
    """回収済みの中間の会話から二度目の移譲をしても、待ち行列の経路は最初の移譲のまま変わらない。  pyfltr: allow-comment"""
    assert ownership.move("child", previous="former", successor="middle", source=("former", "root.json"), root=tmp_path)
    monkeypatch.setattr(session_activity, "root_activity", lambda key, **_: {"status": "終了"})
    controller = _handoff(tmp_path)
    manager = Mock()
    manager.status_owner.return_value = ("next", "root.json")
    taken = asyncio.run(controller._handoff_sessions("next", manager, predecessor="middle", identifier="child"))
    assert taken["sessions"] == [{"session_id": "child", "owner": "next"}]
    grant = ownership.lookup("child", tmp_path)
    assert grant is not None and (grant.owner, grant.source_root, grant.source_writer) == ("next", "former", "root.json")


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


def test_late_notice_after_transfer_reaches_successor_once_without_redelivering_the_result(
    tmp_path, monkeypatch, capsys, old_agents
):
    asyncio.run(
        _receipt_scenario(
            tmp_path, monkeypatch, capsys, old_agents, former_kind="ended-parent", former_waited=True, late_notice=True
        )
    )
