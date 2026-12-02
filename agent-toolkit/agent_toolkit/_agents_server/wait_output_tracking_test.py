"""`_agents_server/wait_output_tracking.py`の振る舞いを検証する。"""

from __future__ import annotations

import json
import pathlib
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._agents_server import responses, resume_waits, state, turn_state, wait_output_tracking
from agent_toolkit._common import session_registry


@pytest.mark.parametrize("namespace", ["mcp__plugin_agent-toolkit_agents_server__", "mcp__agents_server__", ""])
@pytest.mark.parametrize(
    ("operation", "arguments"),
    [
        ("start", {"subagent_md_path": "exec", "extra_params": {}}),
        ("start", {"mode": "delegate", "prompt": "調査", "model_type": "execute"}),
        ("start", {"mode": "explore", "prompt": "調査"}),
        ("start", {"mode": "write", "prompt": "起草"}),
        ("start", {"mode": "shell", "command": "make test", "summary_policy": "終了状態"}),
        ("start_explore", {"prompt": "調査"}),
        ("start_custom", {"prompt": "調査", "model_type": "execute"}),
    ],
)
def test_child_session_is_tracked_for_every_host_tool_name_form(
    namespace: str, operation: str, arguments: dict[str, object]
) -> None:
    """ホストが配送するいずれの修飾形式と`start`の各modeでも孫sessionを追跡対象へ登録する。

    統合前の起動ツール名で記録された呼び出しも同じく追跡する。
    """
    session = state.SessionState("parent-1", "/tmp")

    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {"content": [{"id": "toolu_1", "name": f"{namespace}{operation}", "input": arguments}]},
    )
    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {
            "content": [
                {
                    "tool_use_id": "toolu_1",
                    "content": responses.public_start_response(
                        {"session_id": "child-1", "status": "running", "label": "child"}
                    ),
                }
            ]
        },
    )

    assert session.live_child_session_ids == {"child-1"}
    assert resume_waits.has_pending_auto_resume_targets(session)


def _start_child(session: state.SessionState, tool_use_id: str, child_id: str) -> None:
    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {"content": [{"id": tool_use_id, "name": "mcp__agents_server__start", "input": {"mode": "explore", "prompt": "調査"}}]},
    )
    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {
            "content": [
                {
                    "tool_use_id": tool_use_id,
                    "content": responses.public_start_response({"session_id": child_id, "status": "running", "label": "child"}),
                }
            ]
        },
    )


@pytest.mark.parametrize("collection_first", [True, False])
def test_async_start_replies_do_not_restore_a_collected_child(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, collection_first: bool
) -> None:
    monkeypatch.setattr(
        session_registry, "resolve", lambda _child: session_registry.SessionResolution(session_registry.Resolution.MISSING)
    )
    parent = state.SessionState("parent", str(tmp_path), engine="claude")
    result = {"request_status": "started", "session_id": "child"}
    if not collection_first:
        wait_output_tracking.consume_agents_server_tool_result(parent, "start_status", {}, result)
        activity_token = parent.claude_child_completion_tokens["child"]
        wait_output_tracking.consume_agents_server_tool_result(parent, "start_submit", {}, result)
        assert parent.claude_child_completion_tokens["child"] == activity_token
    wait_output_tracking.consume_agents_wait_output(parent, '{"session_id":"child","status":"completed"}\n')
    wait_output_tracking.consume_agents_server_tool_result(parent, "start_submit", {}, result)
    wait_output_tracking.consume_agents_server_tool_result(parent, "start_status", {}, result)
    assert not parent.live_child_session_ids and not parent.terminal_child_session_ids


@pytest.mark.parametrize("namespace", ["mcp__plugin_agent-toolkit_agents_server__", "mcp__agents_server__", ""])
@pytest.mark.parametrize("delivery", ["reply_started", "reply_ambiguous", "steered", "reply_failed"])
@pytest.mark.parametrize("result_form", ["structured", "text"])
def test_send_message_reactivates_terminal_child_until_observed(namespace: str, delivery: str, result_form: str) -> None:
    session = state.SessionState("parent-1", "/work")
    session.terminal_child_session_ids.add("child-1")
    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {"content": [{"id": "reply", "name": f"{namespace}send_message", "input": {"session_id": "child-1"}}]},
    )
    result = responses.public_send_message_response({"delivery": delivery, "label": "child"})
    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {
            "content": [
                {
                    "tool_use_id": "reply",
                    "content": {"structuredContent": result}
                    if result_form == "structured"
                    else [{"type": "text", "text": json.dumps(result)}],
                }
            ]
        },
    )
    if delivery == "reply_failed":
        assert not session.live_child_session_ids
        assert session.terminal_child_session_ids == {"child-1"}
        return
    assert session.live_child_session_ids == {"child-1"}
    assert not session.terminal_child_session_ids

    wait_output_tracking.consume_agents_server_tool_result(session, "send_message", {"session_id": "child-1"}, result)
    assert session.live_child_session_ids == {"child-1"}
    assert not session.terminal_child_session_ids
    terminal = state.SessionState("child-1", "/work", status="interrupted").public_status()
    wait_output_tracking.consume_agents_server_tool_result(session, "kill", {"session_id": "child-1"}, terminal)
    assert not session.live_child_session_ids
    assert session.terminal_child_session_ids == {"child-1"}
    wait_output_tracking.consume_agents_server_tool_result(session, "kill", {"session_id": "child-1"}, terminal)
    assert not session.live_child_session_ids
    assert session.terminal_child_session_ids == {"child-1"}
    wait_output_tracking.consume_agents_wait_output(session, '{"session_id":"child-1","status":"interrupted"}')
    assert not session.live_child_session_ids
    assert not session.terminal_child_session_ids
    wait_output_tracking.consume_agents_server_tool_result(session, "kill", {"session_id": "child-1"}, terminal)
    wait_output_tracking.consume_agents_server_tool_result(session, "kill", {"session_id": "untracked"}, terminal)
    assert not session.live_child_session_ids
    assert not session.terminal_child_session_ids
    _start_child(session, "next-child", "child-2")
    assert session.live_child_session_ids == {"child-2"}
    wait_output_tracking.consume_agents_server_tool_result(session, "kill", {"session_id": "child-1"}, terminal)
    assert session.live_child_session_ids == {"child-2"}
    assert not session.terminal_child_session_ids


@pytest.mark.parametrize(
    ("content", "is_error", "released"),
    [
        ({"structuredContent": {}}, False, True),
        ([{"type": "text", "text": "{}"}], False, True),
        ({"structuredContent": {}}, True, False),
        ({"isError": True, "structuredContent": {}}, False, False),
        ([{"type": "text", "text": "ToolError: session is running"}], True, False),
        (None, False, False),
    ],
)
def test_stop_after_collection_and_resume_releases_only_on_success(content, is_error, released):
    """空JSONの成功だけで再開した子の観測を終え、失敗では自動再開の対象を維持する。"""
    session = state.SessionState("parent", "/work")
    _start_child(session, "start", "child")
    wait_output_tracking.consume_agents_wait_output(session, '{"session_id":"child","status":"completed"}')
    wait_output_tracking.consume_agents_server_tool_result(
        session, "send_message", {"session_id": "child"}, {"delivery": "reply_started"}
    )
    for index in range(2):
        identifier = f"stop-{index}"
        wait_output_tracking.consume_claude_agents_server_message(
            session,
            {"content": [{"id": identifier, "name": "mcp__agents_server__stop", "input": {"session_id": "child"}}]},
        )
        wait_output_tracking.consume_claude_agents_server_message(
            session, {"content": [{"tool_use_id": identifier, "content": content, "is_error": is_error}]}
        )
        assert resume_waits.has_pending_auto_resume_targets(session) is not released
        assert not session.terminal_child_session_ids
    wait_output_tracking.consume_agents_server_tool_result(
        session, "send_message", {"session_id": "child"}, {"delivery": "reply_started"}
    )
    assert session.live_child_session_ids == {"child"}


@pytest.mark.parametrize(
    ("tool_name", "command"),
    [
        ("Bash", "atk agents wait"),
        ("Bash", "C:/x/atk.cmd agents wait"),
        ("Bash", r"'C:\x\atk.py' agents wait"),
        ("PowerShell", r"& 'C:\x\atk.cmd' agents wait"),
        ("PowerShell", r"& 'C:\x\atk.ps1' agents wait"),
    ],
)
@pytest.mark.asyncio
async def test_child_session_collected_by_agents_wait_leaves_auto_resume_targets(tool_name: str, command: str) -> None:
    """委譲先が`atk agents wait`で回収した孫sessionは、終了を理由とする自動再開の対象から外れる。"""
    session = state.SessionState("parent-1", "/tmp")
    _start_child(session, "toolu_1", "child-1")
    _start_child(session, "toolu_2", "child-2")

    await wait_output_tracking.consume_claude_agents_server_message_async(
        session,
        {"content": [{"id": "toolu_3", "name": tool_name, "input": {"command": command}}]},
    )
    await wait_output_tracking.consume_claude_agents_server_message_async(
        session,
        {
            "content": [
                {
                    "tool_use_id": "toolu_3",
                    "content": [
                        {
                            "type": "text",
                            "text": '{"session_id": "child-1", "status": "completed", "agent_message": "完了"}\n'
                            '{"session_id": "child-2", "status": "running", "notices": []}',
                        }
                    ],
                }
            ]
        },
    )

    assert session.live_child_session_ids == {"child-2"}
    assert resume_waits.has_pending_auto_resume_targets(session)


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.asyncio
async def test_claude_wait_output_does_not_consume_child_restarted_during_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, background: bool
) -> None:
    session = state.SessionState("parent", str(tmp_path), engine="claude")
    for child in ("old-child", "other-child"):
        session.record_child_activity(child)
    text = "\n".join(json.dumps({"session_id": child, "status": "completed"}) for child in ("old-child", "other-child"))
    path = tmp_path / "wait.out"
    path.write_text(text + "\n", encoding="utf-8")
    session.agents_wait_background_outputs.add(str(path))
    run = wait_output_tracking.run_file_operation

    async def restart_after_read(function, /, *args: Any):
        collected = await run(function, *args)
        wait_output_tracking.consume_agents_server_tool_result(
            session, "send_message", {"session_id": "old-child"}, {"delivery": "reply_started"}
        )
        return collected

    monkeypatch.setattr(wait_output_tracking, "run_file_operation", restart_after_read)
    if background:
        await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
    else:
        await wait_output_tracking.consume_agents_wait_output_async(session, text)

    assert session.live_child_session_ids == {"old-child"}
    assert set(session.claude_child_completion_tokens) == {"old-child"}


def test_child_session_collected_by_agents_wait_output_file(tmp_path: pathlib.Path) -> None:
    """生成側が自動保存した待機結果も回収の根拠として読む。"""
    session = state.SessionState("parent-1", "/tmp")
    _start_child(session, "toolu_1", "child-1")
    output = tmp_path / "wait.jsonl"
    output.write_text('{"session_id": "child-1", "status": "failed", "agent_message": ""}\n', encoding="utf-8")

    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {"content": [{"id": "toolu_2", "name": "Bash", "input": {"command": "atk agents wait"}}]},
    )
    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {"content": [{"tool_use_id": "toolu_2", "content": f"保存先: {output}\n行数: 1\n終了: 1件"}]},
    )

    assert not session.live_child_session_ids
    assert not resume_waits.has_pending_auto_resume_targets(session)


@pytest.mark.asyncio
async def test_background_wait_reuses_unchanged_output_but_observes_saved_file_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = state.SessionState("parent", str(tmp_path), engine="codex")
    for child_id in ("first-child", "second-child", "third-child"):
        session.record_child_activity(child_id)
    output = tmp_path / "wait.out"
    saved = tmp_path / "saved.jsonl"
    output.write_text(f"保存先: {saved}\n", encoding="utf-8")
    reads: list[pathlib.Path] = []
    read_text = pathlib.Path.read_text

    def observed_read(path: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        if path in (output, saved):
            reads.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", observed_read)
    monkeypatch.setattr(wait_output_tracking, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + 3_000_000_000))
    session.agents_wait_background_outputs.add(str(output))
    await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
    await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
    assert reads == [output]
    assert session.live_child_session_ids == {"first-child", "second-child", "third-child"}

    saved.write_text('{"session_id":"first-child","status":"completed"}\n', encoding="utf-8")
    await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
    assert session.live_child_session_ids == {"second-child", "third-child"}
    await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
    assert reads == [output, saved]

    with saved.open("a", encoding="utf-8") as stream:
        stream.write('{"session_id":"second-child","status":')
    await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
    assert session.live_child_session_ids == {"second-child", "third-child"}
    with saved.open("a", encoding="utf-8") as stream:
        stream.write('"completed"}\n')
    await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
    assert session.live_child_session_ids == {"third-child"}

    replacement = tmp_path / "replacement"
    replacement.write_text('{"session_id":"third-child","status":"completed"}\n', encoding="utf-8")
    replacement.replace(saved)
    await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
    assert not session.live_child_session_ids
    assert reads == [output, saved, saved, saved, saved]


def test_background_wait_reads_same_size_rewrite_in_coarse_timestamp_window(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = state.SessionState("parent", str(tmp_path), engine="codex")
    for child_id in ("first-child", "other-child"):
        session.record_child_activity(child_id)
    output = tmp_path / "wait.out"
    session.agents_wait_background_outputs.add(str(output))
    second = time.time_ns() // 1_000_000_000 * 1_000_000_000
    monkeypatch.setattr(wait_output_tracking, "_file_stamp", lambda _path: (1, 2, 50, second, second))
    monkeypatch.setattr(wait_output_tracking, "time", SimpleNamespace(time_ns=lambda: second))

    output.write_text('{"session_id":"first-child","status":"completed"}\n', encoding="utf-8")
    wait_output_tracking.consume_agents_wait_background_outputs(session)
    assert session.live_child_session_ids == {"other-child"}
    output.write_text('{"session_id":"other-child","status":"completed"}\n', encoding="utf-8")
    wait_output_tracking.consume_agents_wait_background_outputs(session)
    assert not session.live_child_session_ids


def test_agents_wait_body_lines_are_not_collection_evidence(tmp_path: pathlib.Path) -> None:
    """要約が表示する本文の範囲にある終了行と保存先の行は、その行のsessionを回収済みにしない。

    委譲先の本文は自身の待機の出力を引用し得る。本文の行を根拠にすると、未回収の孫sessionを追跡から外し、
    その終了を理由とする自動再開が起きなくなる。本文の範囲の外にある保存先は従来どおり読む。
    """
    session = state.SessionState("parent-1", "/tmp")
    for index, child_id in enumerate(("child-1", "child-2", "child-3"), start=1):
        _start_child(session, f"toolu_{index}", child_id)
    saved = tmp_path / "saved.jsonl"
    saved.write_text('{"session_id": "child-1", "status": "completed", "agent_message_path": "/body.md"}\n', encoding="utf-8")
    quoted = tmp_path / "quoted.jsonl"
    quoted.write_text('{"session_id": "child-3", "status": "completed"}\n', encoding="utf-8")
    output = (
        f"保存先: {saved}\n行数: 1\n終了: 1件\n"
        "終了行: session_id=child-1 label=なし status=completed agent_message_path=/body.md\n"
        "本文開始: session_id=child-1\n"
        '{"session_id": "child-2", "status": "completed"}\n'
        f"保存先: {quoted}\n"
        "本文終了: session_id=child-1\n"
    )

    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {"content": [{"id": "toolu_4", "name": "Bash", "input": {"command": "atk agents wait"}}]},
    )
    wait_output_tracking.consume_claude_agents_server_message(
        session, {"content": [{"tool_use_id": "toolu_4", "content": output}]}
    )

    assert session.live_child_session_ids == {"child-2", "child-3"}


def _background_agents_wait(session: state.SessionState, tool_use_id: str, output: pathlib.Path) -> None:
    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {"content": [{"id": tool_use_id, "name": "Bash", "input": {"command": "atk agents wait"}}]},
    )
    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {
            "content": [
                {
                    "tool_use_id": tool_use_id,
                    "content": f"Command running in background with ID: bqwu17av0. Output is being written to: {output}. "
                    "You will be notified when it completes.",
                }
            ]
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output_text", "expected_unobserved"),
    [
        ('{"session_id": "child-1", "status": "completed", "agent_message": "完了"}\n', None),
        ('{"session_id": "child-1", "status": "running", "notices": []}\n', ["child-1"]),
        (None, ["child-1"]),
        ("saved-terminal", None),
    ],
    ids=["terminal", "running-only", "no-output", "saved-terminal"],
)
async def test_background_agents_wait_output_releases_collected_child_before_unobserved_record(
    tmp_path: pathlib.Path,
    output_text: str | None,
    expected_unobserved: list[str] | None,
) -> None:
    """背景実行の待機が出力ファイルへ書いた終了行の孫sessionは、未観測として記録しない。

    背景起動のツール結果は起動の通知だけで、結果本文は出力ファイルへ後から書かれる。
    出力ファイルに終了行が無い場合は、従来どおり未観測として記録する。
    """
    from agent_toolkit._agents_server import claude  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    session = state.SessionState("parent-1", "/tmp")
    _start_child(session, "toolu_1", "child-1")
    output = tmp_path / "tasks" / "bqwu17av0.output"
    _background_agents_wait(session, "toolu_2", output)

    assert session.live_child_session_ids == {"child-1"}
    if output_text == "saved-terminal":
        saved = tmp_path / "saved" / "output.txt"
        saved.parent.mkdir()
        saved.write_text('{"session_id": "child-1", "status": "completed", "agent_message": "長い本文"}\n', encoding="utf-8")
        output_text = f"保存先: {saved}\n行数: 1\n終了: 1件\n"
    if output_text is not None:
        output.parent.mkdir(parents=True)
        output.write_text(output_text, encoding="utf-8")
    session.hold_result(turn_state.BackgroundWait({"status": "completed", "agent_message": "待機表明", "error": None}, None))

    (await claude.ClaudeServerManager._finalize_pending_result(session))  # pylint: disable=protected-access

    error = session.error if isinstance(session.error, dict) else {}
    assert error.get("unobservedSessions") == expected_unobserved


@pytest.mark.parametrize("command", ["cat result.jsonl", "echo 'atk agents wait'", "printf '%s' 'atk agents wait'"])
def test_unrelated_bash_output_does_not_release_child_session(command: str) -> None:
    """`atk agents wait`以外のBash出力に同じJSON行が現れても、追跡対象を変えない。"""
    session = state.SessionState("parent-1", "/tmp")
    _start_child(session, "toolu_1", "child-1")

    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {"content": [{"id": "toolu_2", "name": "Bash", "input": {"command": command}}]},
    )
    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {"content": [{"tool_use_id": "toolu_2", "content": '{"session_id": "child-1", "status": "completed"}'}]},
    )

    assert session.live_child_session_ids == {"child-1"}


def test_stderr_saved_jsonl_is_not_wait_collection(tmp_path: pathlib.Path) -> None:
    session = state.SessionState("parent-1", str(tmp_path))
    session.live_child_session_ids.add("child-1")
    output = tmp_path / "stderr.jsonl"
    output.write_text('{"session_id":"child-1","status":"completed"}\n', encoding="utf-8")
    wait_output_tracking.consume_agents_wait_output(session, f"標準エラー保存先: {output}\n標準エラー行数: 1\n")
    assert session.live_child_session_ids == {"child-1"}
    wait_output_tracking.consume_agents_wait_output(session, f"保存先: {output}\n行数: 1\n")
    assert not session.live_child_session_ids


@pytest.mark.parametrize("registry_readable", [True, False])
@pytest.mark.asyncio
async def test_old_background_output_does_not_release_later_turn(tmp_path, monkeypatch, registry_readable):
    parent = state.SessionState("parent", str(tmp_path))
    parent.live_child_session_ids.add("child")
    output = tmp_path / "wait.out"
    output.write_text(json.dumps({"session_id": "child", "status": "completed"}), encoding="utf-8")
    parent.agents_wait_background_outputs.add(str(output))

    async def restart_after_read(function, *args):
        collected = function(*args)
        session_registry.publish(
            "child", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path), turn_seq=2
        )
        if not registry_readable:
            (session_registry.registry_directory() / "child.json").write_text("{", encoding="utf-8")
        return collected

    monkeypatch.setattr(wait_output_tracking, "run_file_operation", restart_after_read)
    await wait_output_tracking.consume_agents_wait_background_outputs_async(parent)

    assert parent.live_child_session_ids == {"child"}
