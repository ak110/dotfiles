"""posttooluseの契約テスト。"""

import json
import pathlib

import pytest

from agent_toolkit._agents_server import (
    agents_wait,
    result_projection,
    service_start_requests,
    service_types,
    shared_layout,
    wait_targets,
)
from agent_toolkit._agents_server import tool_names as _agents_server_tool_names
from agent_toolkit._common import state_paths
from agent_toolkit._common.session_state import read_state, update_state
from agent_toolkit._hooks.review_receipt import forget_reads
from agent_toolkit._testing.posttooluse_support import _isolate_conversation, _load_posttooluse_module, _write_root_status

_POSTTOOLUSE_MODULE = _load_posttooluse_module()


@pytest.mark.parametrize(
    ("event", "tools", "response"),
    [
        (
            "PostToolUseFailure",
            ("mcp__plugin_agent-toolkit_agents_server__start", "mcp__plugin_agent-toolkit_agents_server__show"),
            {},
        ),
        ("PostToolUse", ("mcp__agents_server__start", "mcp__agents_server__show"), {"isError": True}),
        ("PostToolUse", ("functions.exec", "functions.exec"), {"exit_code": 1}),
        (
            "PostToolUse",
            ("functions.exec", "functions.exec"),
            [
                {"type": "input_text", "text": "Script failed\nWall time 0.9 seconds\nOutput:\n"},
                {"type": "input_text", "text": "Script error:\nテスト用の失敗"},
            ],
        ),
    ],
)
def test_stalled_operations_are_reported_before_success_or_user_input(capsys, event, tools, response):
    def observe(tool, target):
        payload = {
            "hook_event_name": event,
            "session_id": "stalled-tool-session",
            "tool_name": tool,
            "tool_input": {"session_id": target},
            "tool_response": response,
        }
        assert _POSTTOOLUSE_MODULE.main(json.dumps(payload)) == 0
        return capsys.readouterr().out

    assert "実行失敗」が続いた" not in observe(tools[0], "first")
    shown = observe(tools[1], "second")
    assert "実行失敗」が続いた" in shown
    assert "個別の入力" in shown and "共通の依存先" in shown
    assert "実行失敗」が続いた" not in observe(tools[1], "second")
    assert not read_state("stalled-tool-session").get("agents_server_sessions")


def test_start_status_warns_only_when_the_same_request_makes_no_progress(capsys):
    def observe(request, status):
        payload = {
            "hook_event_name": "PostToolUse",
            "session_id": "pending-tool-session",
            "tool_name": "mcp__agents_server__start_status",
            "tool_input": {"request_id": request},
            "tool_response": {"structuredContent": status},
        }
        assert _POSTTOOLUSE_MODULE.main(json.dumps(payload)) == 0
        return capsys.readouterr().out

    request = "request"
    assert "が続いた" not in observe(request, {"request_status": "pending"})
    assert not read_state("pending-tool-session").get("agents_server_sessions")
    assert "が続いた" not in observe("another-request", {"request_status": "pending"})
    assert "が続いた" not in observe(request, {"request_status": "pending"})
    assert "が続いた" not in observe(request, {"request_status": "started", "session_id": "child", "status": "running"})
    for _ in range(3):
        assert "が続いた" not in observe(request, {"request_status": "pending"})
    assert "が続いた" not in observe("first-failure", {"request_status": "failed"})
    assert "が続いた" not in observe("second-failure", {"request_status": "failed"})
    assert "実行失敗」が続いた" in observe("second-failure", {"request_status": "failed"})
    assert "が続いた" not in observe(request, {"request_status": "unknown"})
    assert "起動結果が未確定」が続いた" in observe(request, {"request_status": "unknown"})


@pytest.mark.parametrize("tool", ["start_submit", "start_status"])
@pytest.mark.parametrize("request_id", ["01a253c4-0f6e-4c1a-9d2b-3e4f5a6b7c8d", "handoff-previous-session"])
def test_started_response_without_status_registers_the_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, tool: str, request_id: str
) -> None:
    """非同期の起動が返す実際の応答で、子の終了観測・cwd・待機対象を登録する。  pyfltr: allow-comment"""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    for name in ("AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_DELEGATED_SESSION", "CODEX_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    identity: service_types.StartIdentity = {
        "owner": "root-session",
        "digest": "digest",
        "process": "process",
        "cwd": str(tmp_path),
    }
    record = service_types.started(identity, {"session_id": "remote-session", "status": "running"})
    response = service_start_requests._response(request_id, record).structured_content
    assert response is not None and "status" not in response
    payload = {
        "hook_event_name": "PostToolUse",
        "session_id": "root-session",
        "cwd": str(tmp_path),
        "tool_name": f"mcp__plugin_agent-toolkit_agents_server__{tool}",
        "tool_input": {"request_id": request_id},
        "tool_response": {"structuredContent": response},
    }

    assert _POSTTOOLUSE_MODULE.main(json.dumps(payload)) == 0

    state = read_state("root-session")
    assert state["agents_server_sessions"]["remote-session"]["pending_observation"] is True
    assert state["agents_server_cwd_by_session"]["remote-session"] == str(tmp_path)
    assert wait_targets.read_wait_targets("root-session", "root.json", tmp_path) == ({"remote-session"}, None)


def test_list_response_writes_conversation_root_alias(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    shared_layout.status_directory("root-session", tmp_path).mkdir(parents=True)
    payload = {
        "session_id": "current-session",
        "cwd": str(tmp_path),
        "tool_name": "mcp__plugin_agent-toolkit_agents_server__list",
        "tool_input": {},
        "tool_response": {"structuredContent": {"sessions": [], "omitted": 0, "root_session_id": "root-session"}},
    }

    assert _POSTTOOLUSE_MODULE.main(json.dumps(payload)) == 0

    alias = tmp_path / "agents-server" / "aliases" / "current-session.json"
    assert json.loads(alias.read_text(encoding="utf-8")) == {"version": 1, "root_session_id": "root-session"}


@pytest.mark.parametrize(
    ("operation", "structured", "expected"),
    [
        ("start", {"session_id": "remote-session", "turn_id": "turn-1", "status": "running"}, {"remote-session"}),
        # 統合前の起動ツール名を公開する従来のサーバーの応答も同じく扱う。
        ("start_custom", {"session_id": "remote-session", "turn_id": "turn-1", "status": "running"}, {"remote-session"}),
        ("start_shell", {"session_id": "remote-session", "turn_id": "turn-1", "status": "running"}, {"remote-session"}),
        ("send_message", {"delivery": "reply_started"}, {"remote-session"}),
        ("send_message", {"delivery": "reply_ambiguous"}, {"remote-session"}),
        # 既存turnへ追送するsteerは、新しい待機対象として登録しない。
        ("send_message", {"delivery": "steered"}, set()),
    ],
)
def test_start_and_reply_register_wait_target_for_caller(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    operation: str,
    structured: dict[str, object],
    expected: set[str],
) -> None:
    """開始または再開したsessionを、PostToolUseの呼出主体の待機対象へ登録する。"""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    tool_input: dict[str, object] = {"session_id": "remote-session"}
    if operation in _agents_server_tool_names.RECORDED_START_OPERATIONS:
        tool_input = {"prompt": "委譲する", "cwd": str(tmp_path)}

    exit_code = _POSTTOOLUSE_MODULE.main(
        json.dumps(
            {
                "session_id": "root-session",
                "cwd": str(tmp_path),
                "tool_name": f"mcp__plugin_agent-toolkit_agents_server__{operation}",
                "tool_input": tool_input,
                "tool_response": {"structuredContent": structured},
            }
        )
    )

    retained, error = wait_targets.read_wait_targets(
        "root-session",
        "root.json",
        tmp_path,
    )
    assert exit_code == 0
    assert retained == expected
    assert error is None


def test_reply_after_resume_registers_under_mcp_root_and_wait_collects_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`claude --resume`後の最初の操作が`send_message`でも、`atk agents wait`がそのturnの結果を受け取る。

    MCPサーバーは起動時の識別子のルートへ書き、会話側は再開した会話の識別子で動く。
    旧ルートの状態ディレクトリが残り索引が無い状態で、応答の`root_session_id`から索引を作成せず
    環境変数のルートへ登録すると、待機は旧ルートを読んで対象不在で終わる。
    """
    _isolate_conversation(monkeypatch, tmp_path, "conversation-session")
    _write_root_status(tmp_path, "conversation-session", [])
    mcp_root = _write_root_status(tmp_path, "mcp-root", [{"session_id": "remote-session", "status": "running"}])

    exit_code = _POSTTOOLUSE_MODULE.main(
        json.dumps(
            {
                "session_id": "conversation-session",
                "cwd": str(tmp_path),
                "tool_name": "mcp__plugin_agent-toolkit_agents_server__send_message",
                "tool_input": {"session_id": "remote-session", "prompt": "続行"},
                "tool_response": {"structuredContent": {"delivery": "reply_started", "root_session_id": "mcp-root"}},
            }
        )
    )
    assert exit_code == 0
    assert wait_targets.read_wait_targets("mcp-root", "root.json", tmp_path) == ({"remote-session"}, None)
    assert wait_targets.read_wait_targets("conversation-session", "root.json", tmp_path) == (set(), None)

    results = mcp_root / "results"
    results.mkdir()
    terminal = {"session_id": "remote-session", "status": "completed", "turn_seq": 2, "agent_message": "完了"}
    (results / "remote-session.json").write_text(json.dumps(terminal), encoding="utf-8")
    capsys.readouterr()

    wait_exit = agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "conversation-session"}, state_root=tmp_path)

    lines = capsys.readouterr().out.splitlines()
    assert wait_exit == 0
    delivered = [json.loads(line) for line in lines]
    for row in delivered:
        row.pop("agent_message_path")
    assert delivered == [{"session_id": "remote-session", "status": "completed", "agent_message": "完了"}]


@pytest.mark.parametrize(
    ("operation", "structured"),
    [
        ("show", {"session_id": "remote-session", "status": "running", "root_session_id": "mcp-root"}),
        ("send_message", {"delivery": "steered", "root_session_id": "mcp-root"}),
        ("kill", {"status": "interrupted", "kill_requested": True, "root_session_id": "mcp-root"}),
    ],
)
@pytest.mark.parametrize("delegated", [False, True], ids=["conversation", "delegate"])
def test_any_response_with_root_writes_alias_except_in_delegate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    operation: str,
    structured: dict[str, object],
    delegated: bool,
) -> None:
    _isolate_conversation(monkeypatch, tmp_path, "conversation-session")
    if delegated:
        monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "owner-session")
    _write_root_status(tmp_path, "mcp-root", [])

    exit_code = _POSTTOOLUSE_MODULE.main(
        json.dumps(
            {
                "session_id": "conversation-session",
                "cwd": str(tmp_path),
                "tool_name": f"mcp__plugin_agent-toolkit_agents_server__{operation}",
                "tool_input": {"session_id": "remote-session"},
                "tool_response": {"structuredContent": structured},
            }
        )
    )

    alias = tmp_path / "agents-server" / "aliases" / "conversation-session.json"
    assert exit_code == 0
    assert alias.exists() is not delegated
    if not delegated:
        assert json.loads(alias.read_text(encoding="utf-8")) == {"version": 1, "root_session_id": "mcp-root"}


def test_start_registers_wait_target_for_delegated_caller(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "root-session")
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "delegate-session")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)

    exit_code = _POSTTOOLUSE_MODULE.main(
        json.dumps(
            {
                "session_id": "delegate-session",
                "cwd": str(tmp_path),
                "tool_name": "mcp__plugin_agent-toolkit_agents_server__start",
                "tool_input": {"prompt": "委譲する", "cwd": str(tmp_path)},
                "tool_response": {"structuredContent": {"session_id": "remote-session", "status": "running"}},
            }
        )
    )

    retained, error = wait_targets.read_wait_targets(
        "root-session",
        "delegate-session.json",
        tmp_path,
    )
    assert exit_code == 0
    assert retained == {"remote-session"}
    assert error is None
    assert not (
        shared_layout.wait_targets_directory(
            "root-session",
            "root.json",
            tmp_path,
        )
    ).exists()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("via", ["terminal", "jsonl", "mcp"])
def test_receipt_shortens_only_guidance_already_read_and_received_by_recipient(tmp_path, via) -> None:
    recipient = "6e52e871-44ac-4011-a502-97e16b3a7b0b"
    item = {"status": "completed", "agent_message": "指摘1件", "next_action": "個別のエラーを確かめてください。"}
    first = result_projection.with_result_next_action(item, "example-review")
    unread_recipient = "3f74bbd3-197f-4df8-85d1-a4b9c258d840"
    assert result_projection.concise_review_receipt(first, unread_recipient) == first
    update_state(
        recipient,
        lambda state: {
            **state,
            "exec_review_receipt_sources": {"main": {"read": {"SKILL.md": True, "reviewee-standards": True}}},
        },
    )
    assert result_projection.concise_review_receipt(first, recipient) == first
    assert result_projection.concise_review_receipt(first, recipient) == first
    if via == "mcp":
        tool_name, tool_input = "mcp__agents_server__send_message", {}
        response = {"structuredContent": {"previous_result": first}}
    else:
        tool_name, tool_input = "Bash", {"command": "atk agents wait"}
        action = result_projection.REVIEW_RESULT_NEXT_ACTION
        response = (
            "終了行: session_id=review status=completed "
            f"next_action={action} read_requirements={json.dumps(first['read_requirements'], ensure_ascii=False)}"
            if via == "terminal"
            else json.dumps(first, ensure_ascii=False)
        )
    payload = {
        "session_id": recipient,
        "hook_event_name": "PostToolUse",
        "cwd": str(tmp_path),
        "tool_name": tool_name,
        "tool_input": tool_input,
        "tool_response": response,
    }
    failure = {**payload, "hook_event_name": "PostToolUseFailure"}
    assert _POSTTOOLUSE_MODULE.main(json.dumps(failure)) == 0
    assert result_projection.concise_review_receipt(first, recipient) == first
    assert _POSTTOOLUSE_MODULE.main(json.dumps(payload)) == 0
    short = result_projection.concise_review_receipt(first, recipient)
    assert short["agent_message"] == item["agent_message"]
    assert "reviewee-standards" not in short["next_action"]
    assert item["next_action"] in short["next_action"]
    assert short["read_requirements"] == first["read_requirements"]
    assert result_projection.concise_review_receipt(first, None) == first
    changed = result_projection.with_result_next_action(item, "reader-fit-review")
    assert result_projection.concise_review_receipt(changed, recipient) == changed
    forget_reads(recipient, "main", retain_requirements=True)
    assert result_projection.concise_review_receipt(first, recipient) == first


def test_mcp_next_action_shortens_only_delivered_guidance(tmp_path: pathlib.Path) -> None:
    recipient = "mcp-receipt-subject"
    tool_name = "mcp__agents_server__send_message"
    finished = result_projection.with_result_next_action(
        {"status": "completed", "agent_message": "- 気付いた改善点: 記録する。"}, "lane-01-exec"
    )
    projection = result_projection.concise_review_receipt
    assert projection(finished, recipient) == finished
    result = {"structuredContent": {"previous_result": finished}}
    payload = {
        "session_id": recipient,
        "hook_event_name": "PostToolUse",
        "cwd": str(tmp_path),
        "tool_name": tool_name,
        "tool_input": {},
    }
    assert _POSTTOOLUSE_MODULE.main(json.dumps({**payload, "tool_response": {**result, "isError": True}})) == 0
    assert projection(finished, recipient) == finished
    assert _POSTTOOLUSE_MODULE.main(json.dumps({**payload, "tool_response": result})) == 0
    changed = {
        **finished,
        "agent_message": "- 気付いた改善点: 別の記録を残す。",
        "next_action": f"{finished['next_action']}\n個別の失敗診断を確認する。",
    }
    actual = projection(changed, recipient)
    assert {key: val for key, val in actual.items() if key != "next_action"} == {
        key: val for key, val in changed.items() if key != "next_action"
    }
    assert len(actual["next_action"]) < len(changed["next_action"])
    assert "個別の失敗診断を確認する。" in actual["next_action"]
    assert projection(changed, "other-mcp-subject") == changed
    failed = {**changed, "status": "failed"}
    assert projection(failed, recipient) == failed
