import asyncio
import concurrent.futures
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    commands,
    handoff_wait,
    handoff_wait_results,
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
    wait_receipt,
    wait_run,
    wait_summary,
)
from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._common import (
    process_identity,
    process_loop_session,
    runtime_environment,
    session_activity,
    session_record_paths,
    session_registry,
    state_paths,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._hooks import agents_server_observations
from agent_toolkit._testing.agents_server_support import _complete
from agent_toolkit._testing.agents_wait_support import _write_own_status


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


def test_next_handoff_preserves_physical_parent_and_past_waiters(tmp_path):
    previous = ownership.move(
        "child",
        previous="before",
        successor="middle",
        source=("initial", "root.json"),
        wait_stashes=(("initial", "root.json", "first"),),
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
        wait_stashes=(("middle", "root.json", "second"),),
        root=tmp_path,
    )
    assert final is not None
    assert final.physical_parent == "before"
    assert final.wait_stashes == (("initial", "root.json", "first"), ("middle", "root.json", "second"))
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
    monkeypatch.setattr(session_registry, "delegation_children", lambda **_: {"former": children})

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


def test_wait_reads_only_transferred_material_from_old_inbox_and_stash(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: False)
    old = shared_layout.status_directory("former", tmp_path)
    archived = old / "wait-results" / "root.json"
    stash = archived / "before"
    result_dir = stash / "results"
    result_dir.mkdir(parents=True)
    notices = shared_layout.notices_directory("former", tmp_path)
    notices.mkdir()
    (notices / "child-notice.1.json").write_text(
        json.dumps({"version": 1, "session_id": "child-notice", "sent_at": "2026-11-29T00:00:00Z", "body": "通知"}),
        encoding="utf-8",
    )
    (notices / "other.1.json").write_text(
        json.dumps({"version": 1, "session_id": "other", "sent_at": "2026-11-29T00:00:00Z", "body": "別の会話の通知"}),
        encoding="utf-8",
    )
    (result_dir / "child-result.json").write_text(
        json.dumps({"status": "completed", "owner_status_file": "root.json"}),
        encoding="utf-8",
    )
    (archived / "current.json").write_text(wait_run.CurrentRun(run_id="before").model_dump_json(), encoding="utf-8")
    run = wait_run.RunningRun(run_id="before", targets=["child-result"]).publish(
        '{"status":"completed","session_id":"child-result"}', 0, "stdout"
    )
    (archived / "before.json").write_text(run.model_dump_json(), encoding="utf-8")
    (archived / "current.json").write_text(wait_run.CurrentRun(run_id="later").model_dump_json(), encoding="utf-8")
    later = wait_run.RunningRun(run_id="later", targets=["sibling"])
    (archived / "later.json").write_text(later.model_dump_json(), encoding="utf-8")
    for identifier in ("child-result", "child-notice"):
        source = ("former", "root.json")
        wait_stashes = handoff_wait.pending_stashes(source, identifier, tmp_path)
        assert ownership.move(
            identifier, previous="former", successor="next", source=source, wait_stashes=wait_stashes, root=tmp_path
        )
    old_run = archived / "before.json"
    assert agents_wait._consume_wait_result(old_run, recipient_session_id="former", state_root=tmp_path) == 0  # pylint: disable=protected-access
    assert "child-result" not in capsys.readouterr().out
    assert isinstance(consumed := wait_run.read_run(old_run), wait_run.ConsumedRun)
    assert not consumed.output
    assert (result_dir / "child-result.json").is_file()
    environment = {"CLAUDE_CODE_SESSION_ID": "next"}
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) == 0
    delivered = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {row["session_id"] for row in delivered} == {"child-result", "child-notice"}
    assert any(row.get("notices") == [{"body": "通知"}] for row in delivered)
    assert (notices / "other.1.json").is_file()
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) != 0
    assert not capsys.readouterr().out


@pytest.mark.parametrize("engine", ("claude", "codex", "agy"))
@pytest.mark.parametrize("received", ("none", "partial", "marker-only", "full", "repl", "input"))
def test_transfer_wait_uses_saved_tool_result_for_interrupted_delivery(tmp_path, monkeypatch, engine, received):
    route = ("former", "root.json")
    base = shared_layout.status_directory(route[0], tmp_path) / "wait-results" / route[1]
    result_dir = base / "attempt" / "results"
    result_dir.mkdir(parents=True)
    (result_dir / "child.json").write_text("{}", encoding="utf-8")
    run_path = base / "attempt.json"
    result = {"session_id": "child", "status": "completed", "agent_message": "done"}
    published = wait_run.RunningRun(run_id="attempt", targets=["child"]).publish(json.dumps(result), 0, "stdout")
    run_path.write_text(published.model_dump_json(), encoding="utf-8")
    marker = wait_run.handoff_receipt_line(run_path)
    complete = f"{marker}\n{wait_summary.terminal_line(result)}\n{wait_summary.body_block('child', 'done')}"
    output = {
        "none": "",
        "partial": marker[:-4],
        "marker-only": marker + "\n",
        "full": complete,
        "repl": f"<result>{complete}</result>",
        "input": complete,
    }[received]
    if engine == "codex":
        response_type = "custom_tool_call" if received == "input" else "custom_tool_call_output"
        shell_result = json.dumps({"chunk_id": "test", "output": output}, ensure_ascii=False)
        row = {"type": "response_item", "payload": {"type": response_type, "output": [{"text": shell_result}]}}
    elif engine == "agy":
        row = {
            "type": "tool",
            "source": "SYSTEM",
            "step_index": 1,
            "state": "DONE",
            "tool_name": "run_command",
            "tool_info": {"parameters": {"command": output}} if received == "input" else {"result": output},
        }
    else:
        content_type = "tool_use" if received == "input" else "tool_result"
        row = {"type": "user", "message": {"content": [{"type": content_type, "content": output}]}}
    log = tmp_path / "tool.jsonl"
    log.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        session_record_paths,
        "find_session_record",
        lambda *_args, **_kwargs: session_record_paths.SessionRecord(engine, (log,)),
    )
    receipts = wait_receipt.HandoffReceipts(tmp_path)
    found = handoff_wait.pending_stashes(route, "child", tmp_path, owner="former", receipts=receipts)
    assert found == (() if received in {"full", "repl"} else ((*route, "attempt"),))
    assert (result_dir / "child.json").is_file()


def _former_waited(tmp_path, monkeypatch, capsys, environment, *, replay, received, final_turn=None):
    results = shared_layout.results_directory("former", tmp_path)
    results.mkdir(parents=True, exist_ok=True)
    _write_own_status(results, [{"session_id": "child"}])
    payload = {"status": "completed", "agent_message": "handoff-result"}
    if final_turn is not None:
        payload.update(turn_seq=final_turn, finalized_at="2026-11-29T00:00:01Z")
    (results / "child.json").write_text(json.dumps(payload), encoding="utf-8")
    notify.save_notification(
        "handoff-notice", shared_roots.StatusFileIdentity("former", "root.json", "child"), state_root=tmp_path
    )
    monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: True)
    if replay:
        with monkeypatch.context() as patcher:
            patcher.setattr(agents_wait, "_print_public", Mock(side_effect=KeyboardInterrupt))
            with pytest.raises(KeyboardInterrupt):
                agents_wait.wait_for_result(environment=environment, state_root=tmp_path)
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) == 0
    printed = capsys.readouterr().out
    assert printed.startswith(wait_run.HANDOFF_RECEIPT_PREFIX)
    log = tmp_path / "host.jsonl"
    host_row = {"type": "user", "message": {"content": [{"type": "tool_result", "content": printed if received else ""}]}}
    log.write_text(json.dumps(host_row) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        session_record_paths,
        "find_session_record",
        lambda *_args, **_kwargs: session_record_paths.SessionRecord("claude", (log,)),
    )


def _assert_successor_receives_once(tmp_path, monkeypatch, capsys, *, received):
    monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: False)
    successor = {"CLAUDE_CODE_SESSION_ID": "next"}
    assert (agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 0) is not received
    delivered = capsys.readouterr().out
    assert (delivered.count("handoff-result"), delivered.count("handoff-notice")) == ((0, 0) if received else (1, 1))
    assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) != 0
    assert not capsys.readouterr().out


@pytest.mark.parametrize("replay", (False, True))
@pytest.mark.parametrize("received", (False, True))
@pytest.mark.parametrize("process_loop", (False, True))
def test_transfer_preserves_wait_stash_after_stdout_success(tmp_path, capsys, monkeypatch, replay, received, process_loop):
    source = ("former", "root.json")
    environment = {"CLAUDE_CODE_SESSION_ID": "former"}
    if process_loop:
        environment.update(AGENT_TOOLKIT_PROCESS_LOOP_SESSION="1", AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID="former")
    _former_waited(tmp_path, monkeypatch, capsys, environment, replay=replay, received=received)
    receipts = wait_receipt.HandoffReceipts(tmp_path)
    stashes = handoff_wait.pending_stashes(source, "child", tmp_path, owner="former", receipts=receipts)
    assert bool(stashes) is not received
    assert ownership.move("child", previous="former", successor="next", source=source, wait_stashes=stashes, root=tmp_path)
    _assert_successor_receives_once(tmp_path, monkeypatch, capsys, received=received)


@pytest.mark.parametrize("received", (False, True))
def test_successor_distinguishes_a_replayed_notice_from_a_new_notice_with_the_same_body(
    tmp_path, capsys, monkeypatch, received
):
    route = "former", "root.json"
    writer = shared_roots.StatusFileIdentity(*route, "child")
    _write_own_status(shared_layout.results_directory("former", tmp_path), [{"session_id": "child"}])
    notify.save_notification("同じ本文", writer, state_root=tmp_path)
    monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: True)
    assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "former"}, state_root=tmp_path) == 0
    printed = capsys.readouterr().out
    run_group = shared_layout.status_directory("former", tmp_path) / "wait-results" / "root.json"
    current = wait_run.read_current(run_group / "current.json")
    assert current is not None
    run = wait_run.read_run(run_group / f"{current.run_id}.json")
    assert isinstance(run, wait_run.ForegroundDeliveredRun)
    original = json.loads(run.output)["notices"][0]
    assert original["notice_id"]
    notice_file = next(
        line.removeprefix("通知本文ファイル: ") for line in printed.splitlines() if line.startswith("通知本文ファイル: ")
    )
    assert f"通知ID: {original['notice_id']}" in Path(notice_file).read_text(encoding="utf-8")

    log = tmp_path / "observed.jsonl"
    row = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": f"<result>{printed}</result>" if received else ""}]},
    }
    log.write_text(json.dumps(row) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        session_record_paths,
        "find_session_record",
        lambda *_args, **_kwargs: session_record_paths.SessionRecord("claude", (log,)),
    )
    receipts = wait_receipt.HandoffReceipts(tmp_path)
    stashes = handoff_wait.pending_stashes(route, "child", tmp_path, owner="former", receipts=receipts)
    assert bool(stashes) is not received
    notify.save_notification("同じ本文", writer, state_root=tmp_path)
    assert ownership.move("child", previous="former", successor="next", source=route, wait_stashes=stashes, root=tmp_path)

    monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: False)
    successor = {"CLAUDE_CODE_SESSION_ID": "next"}
    assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 0
    observed = json.loads(capsys.readouterr().out)["notices"]
    ids = [notice["notice_id"] for notice in observed]
    assert len(ids) == len(set(ids)) == (1 if received else 2)
    assert (original["notice_id"] in ids) is not received
    assert {notice["body"] for notice in observed} == {original["body"]}
    assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) != 0
    assert not capsys.readouterr().out


@pytest.mark.parametrize("interruption", ["none", "body", "foreground", "next-owner", "next-owner-received", "no-notices"])
@pytest.mark.parametrize("latest_received", [False, True])
def test_successor_waits_for_latest_once_and_keeps_earlier_results(
    tmp_path, monkeypatch, capsys, latest_received, interruption
):
    identifier = "child"
    inbox = shared_layout.results_directory("former", tmp_path) / "child.json"
    inbox.parent.mkdir(parents=True)
    _write_own_status(inbox.parent, [{"session_id": identifier}])

    def payload(turn, seconds, body):
        return {
            "status": "completed",
            "turn_seq": turn,
            "finalized_at": f"2026-12-03T00:00:{seconds:02}+00:00",
            "agent_message": body,
        }

    def archive(parent, run_id, result):
        folder = shared_layout.status_directory(parent, tmp_path) / "wait-results" / "root.json"
        stash = folder / run_id / "results"
        stash.mkdir(parents=True)
        (stash / "child.json").write_text(json.dumps(result), encoding="utf-8")
        run = (
            wait_run.RunningRun(run_id=run_id, targets=[identifier])
            .publish(
                json.dumps({"session_id": identifier, "status": "completed", "agent_message": result["agent_message"]}),
                0,
                "stdout",
                retain_for_handoff=True,
            )
            .deliver(continuable=False)
        )
        path = folder / f"{run_id}.json"
        path.write_text(run.model_dump_json(), encoding="utf-8")
        return path

    oldest = payload(1, 3, "oldest")
    older_same_turn = payload(4, 12, "older-same-turn")
    latest = payload(4, 16, "latest-result")
    archive("former", "z-last-name", oldest)
    archive("middle", "a-first-name", oldest)
    archive("middle", "same-turn", older_same_turn)
    if latest_received:
        received_path = archive("middle", "already-read", latest)
        log = tmp_path / "middle-transcript.jsonl"
        row = {"session_id": identifier, "status": "completed", "agent_message": latest["agent_message"]}
        visible = (
            f"{wait_run.handoff_receipt_line(received_path)}\n"
            f"{wait_summary.terminal_line(row)}\n{wait_summary.body_block(identifier, latest['agent_message'])}"
        )
        receipt = {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": visible}]},
        }
        log.write_text(json.dumps(receipt) + "\n", encoding="utf-8")
        monkeypatch.setattr(
            session_record_paths,
            "find_session_record",
            lambda owner, **_: session_record_paths.SessionRecord("claude", (log,)) if owner == "middle" else None,
        )
    else:
        retained_results.publish_result(inbox, latest)
    unrelated = inbox.with_name("unrelated.json")
    retained_results.publish_result(unrelated, payload(9, 1, "unrelated"))
    writer = shared_roots.StatusFileIdentity("former", "child.json", identifier)
    if interruption != "no-notices":
        notify.save_notification("同文の通知", writer, state_root=tmp_path)
        notify.save_notification("同文の通知", writer, state_root=tmp_path)
    receipts = wait_receipt.HandoffReceipts(tmp_path)
    source = ("former", "root.json")
    for previous, successor in (("former", "middle"), ("middle", "next")):
        options = {"include_received_results": True} if latest_received else {}
        pins = handoff_wait.pending_stashes(
            (previous, "root.json"), identifier, tmp_path, owner=previous, receipts=receipts, **options
        )
        assert ownership.move(
            identifier, previous=previous, successor=successor, source=source, wait_stashes=pins, root=tmp_path
        )
    environment = {"CLAUDE_CODE_SESSION_ID": "next"}
    monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: False)
    if interruption in {"next-owner", "next-owner-received"}:
        monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: True)
        assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) == 0
        printed = capsys.readouterr().out
        route = ("next", "root.json")
        pins = handoff_wait.pending_stashes(route, identifier, tmp_path)
        if interruption == "next-owner-received":
            log = tmp_path / "next-transcript.jsonl"
            receipt = {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "content": printed}]},
            }
            log.write_text(json.dumps(receipt) + "\n", encoding="utf-8")
            monkeypatch.setattr(
                session_record_paths,
                "find_session_record",
                lambda *_a, **_kw: session_record_paths.SessionRecord("claude", (log,)),
            )
            pins = handoff_wait.pending_stashes(
                route,
                identifier,
                tmp_path,
                owner="next",
                receipts=wait_receipt.HandoffReceipts(tmp_path),
                include_received_results=True,
            )
        assert ownership.move(identifier, previous="next", successor="last", source=source, wait_stashes=pins, root=tmp_path)
        environment = {"CLAUDE_CODE_SESSION_ID": "last"}
        monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: False)
    elif interruption in {"body", "foreground"}:
        with monkeypatch.context() as patcher, pytest.raises(KeyboardInterrupt):
            if interruption == "foreground":
                patcher.setattr(agents_wait, "_print_public", Mock(side_effect=KeyboardInterrupt))
            else:
                patcher.setattr(agents_wait._BodyFileWriter, "write", Mock(side_effect=KeyboardInterrupt))
            agents_wait.wait_for_result(environment=environment, state_root=tmp_path)
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) == 0
    raw = capsys.readouterr().out
    (row,) = [json.loads(line) for line in raw.splitlines()]
    assert row["session_id"] == identifier
    assert row.get("agent_message") == (None if latest_received or interruption == "next-owner-received" else "latest-result")
    assert "oldest" not in raw and "older-same-turn" not in raw
    notices = row.get("notices", [])
    assert len({notice["notice_id"] for notice in notices}) == (
        0 if interruption in {"next-owner-received", "no-notices"} else 2
    )
    if row["status"] == "running":
        assert "handoff_history_path" in row["next_action"]
    history = json.loads(Path(row["handoff_history_path"]).read_text(encoding="utf-8"))
    assert sorted((item["turn_seq"], item["agent_message"]) for item in history) == [(1, "oldest"), (4, "older-same-turn")]
    assert unrelated.is_file()
    assert agents_wait.wait_for_result(environment=environment, state_root=tmp_path) != 0
    assert not capsys.readouterr().out


def test_successor_excludes_other_callers_and_reclaims_children_from_both_predecessors(tmp_path, monkeypatch):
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
    monkeypatch.setattr(
        process_loop_session,
        "rotation_predecessors",
        lambda key, **_: {"middle": frozenset({"former"}), "next": frozenset({"former", "middle"})}.get(key, frozenset()),
    )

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
        with pytest.raises(ActionableError, match="交代系列"):
            await handoff("unrelated", manager, predecessor="former", identifier=None)
        result = await handoff("middle", manager, predecessor="former", identifier="left")
        assert result == {"sessions": [{"session_id": "left", "owner": "middle"}], "skipped": []}
        handoff = service()._handoff_sessions  # pylint: disable=protected-access
        left = await handoff("next", manager, predecessor="former", identifier="left")
        right = await handoff("next", manager, predecessor="former", identifier="right")
        assert left["sessions"][0]["owner"] == right["sessions"][0]["owner"] == "next"
        assert {row.session_id for row in ownership.children("next", tmp_path)} == {"left", "right"}
        assert await handoff("next", manager, predecessor="former", identifier="left") == left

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
                "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
                "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "middle",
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

        env = {**parent.caller.environment, "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "parent", "AI_AGENT": "1"}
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

        monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: False)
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


async def _receipt_scenario(tmp_path, monkeypatch, capsys, *, former_kind, replay, received, after_receipt=None):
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
    _former_waited(
        tmp_path,
        monkeypatch,
        capsys,
        {"CLAUDE_CODE_SESSION_ID": "former"},
        replay=replay,
        received=received,
        final_turn=1 if after_receipt is not None else None,
    )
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
            with monkeypatch.context() as hook:
                hook.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
                hook.setattr(state_paths, "state_dir", lambda: tmp_path)
                warnings = agents_server_observations.observe_tool(
                    {"tool_input": arguments, "tool_response": inspection.structured_content},
                    "caller",
                    "mcp__agents_server__list",
                    arguments,
                    moved_to_background=False,
                )
                assert not warnings
                alias = tmp_path / "agents-server" / "aliases" / "caller.json"
                assert json.loads(alias.read_text(encoding="utf-8"))["root_session_id"] == "next"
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
        if after_receipt is not None:
            _assert_notice_after_transferred_completion(tmp_path, monkeypatch, capsys, after_receipt)
        else:
            _assert_successor_receives_once(tmp_path, monkeypatch, capsys, received=received)
    finally:
        for item in service.managers.conversations.values():
            item.manager.sessions.clear()
            await item.manager.close()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("received", (False, True))
@pytest.mark.parametrize("replay", (False, True))
@pytest.mark.parametrize("former_kind", ("ended-parent", "turn-ended-middle"))
def test_public_transfer_delivers_only_unreceived_wait_output(tmp_path, monkeypatch, capsys, former_kind, replay, received):
    asyncio.run(_receipt_scenario(tmp_path, monkeypatch, capsys, former_kind=former_kind, replay=replay, received=received))


def _assert_notice_after_transferred_completion(tmp_path, monkeypatch, capsys, condition):
    terminal_turn = 1 if condition in {"received", "temporarily-unreadable"} else 2
    running = condition == "later-running"
    process = process_identity.ProcessIdentity.of(os.getpid())
    assert process is not None
    session_registry.publish(
        "child",
        state=session_registry.PublicationState.PENDING_RUNNING
        if running
        else session_registry.PublicationState.RESULT_COMPLETED,
        processes=(process,) if running else (),
        engine="codex",
        cwd=str(tmp_path),
        turn_seq=terminal_turn,
        launcher_session_id="former",
        state_root=tmp_path,
    )
    identity = shared_roots.StatusFileIdentity("former", "root.json", "child")
    if condition != "unpublished":
        notify.save_notification("終了後に届いた案内", identity, state_root=tmp_path)
    monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: False)
    successor = {"CLAUDE_CODE_SESSION_ID": "next"}
    if condition == "temporarily-unreadable":
        with monkeypatch.context() as read:
            read.setattr(handoff_wait_results, "collect", Mock(side_effect=OSError("fixture: 終了結果を一時的に読めない")))
            assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 6
            assert "fixture: 終了結果を一時的に読めない" in capsys.readouterr().err
    assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 0
    output = capsys.readouterr().out
    rows = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    [child] = [row for row in rows if row.get("session_id") == "child"]
    assert child["status"] == ("running" if running else "completed")
    assert ("終了後に届いた案内" in output) == (condition != "unpublished")
    assert "handoff-result" not in output
    if running:
        return
    waiting = shared_layout.wait_targets_directory("next", "root.json", tmp_path) / "child.json"
    if terminal_turn == 1:
        assert "next_action" not in child
        assert child["result_received"] is True and child["result_received_by"] == "former"
        assert not waiting.exists()
        notify.save_notification("後から届いた別の案内", identity, state_root=tmp_path)
        assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 0
        repeated_output = capsys.readouterr().out
        [repeated] = [json.loads(line) for line in repeated_output.splitlines() if line.startswith("{")]
        assert repeated["status"] == "completed"
        assert repeated["result_received"] is True and repeated["result_received_by"] == "former"
        assert "後から届いた別の案内" in repeated_output and "agent_message" not in repeated
        assert "next_action" not in repeated and not waiting.exists()
    else:
        assert "結果の受領は未確認" in child["next_action"]
        assert waiting.is_file()
        assert "agent_message" not in child and "result_received" not in child
        assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 0
        [unreceived] = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
        assert unreceived["status"] == "completed" and "結果の受領は未確認" in unreceived["next_action"]
        result = shared_layout.results_directory("former", tmp_path) / "child.json"
        retained_results.publish_result(
            result,
            {
                "status": "completed",
                "turn_seq": terminal_turn,
                "finalized_at": "2026-11-29T00:00:02Z",
                "agent_message": "later-result",
            },
        )
        assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 0
        assert capsys.readouterr().out.count("later-result") == 1
        assert not waiting.exists()
        notify.save_notification("後任が回収した後の案内", identity, state_root=tmp_path)
        assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 0
        notice_output = capsys.readouterr().out
        [after_receipt] = [json.loads(line) for line in notice_output.splitlines() if line.startswith("{")]
        assert after_receipt["status"] == "completed"
        assert after_receipt["result_received"] is True and after_receipt["result_received_by"] == "next"
        assert "後任が回収した後の案内" in notice_output and "later-result" not in notice_output
        assert "next_action" not in after_receipt and not waiting.exists()
        assert agents_wait.wait_for_result(environment=successor, state_root=tmp_path) == 10
        assert "later-result" not in capsys.readouterr().out


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize(
    "condition", ("received", "later-unreceived", "later-running", "temporarily-unreadable", "unpublished")
)
def test_late_notice_keeps_terminal_status_without_redelivery(tmp_path, monkeypatch, capsys, condition):
    asyncio.run(
        _receipt_scenario(
            tmp_path,
            monkeypatch,
            capsys,
            former_kind="ended-parent",
            replay=False,
            received=True,
            after_receipt=condition,
        )
    )
