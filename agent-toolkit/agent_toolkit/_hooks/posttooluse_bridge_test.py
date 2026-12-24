"""Code Modeにも届く設定hookから背景観測とCron装着要求を配送する。"""

import json
import pathlib

import pytest

from agent_toolkit._common import function_hook_requests
from agent_toolkit._hooks import background_tasks, posttooluse


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
@pytest.mark.parametrize("background_requested", [True, False])
def test_background_result_sends_original_command(monkeypatch, event, background_requested):
    observed = []
    monkeypatch.setattr(function_hook_requests, "enqueue", lambda *args, **kwargs: observed.append(args))
    posttooluse.main(
        json.dumps(
            {
                "session_id": "bridge",
                "hook_event_name": event,
                "tool_name": "Bash",
                "cwd": "",
                "tool_input": {"command": "atk agents wait", "run_in_background": background_requested},
                "tool_response": {"backgroundTaskId": "background-id"},
            }
        )
    )
    assert observed == [("bridge", "background_task", {"id": "background-id", "command": "atk agents wait"})]


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
def test_repl_bash_start_and_finish_without_background_task_id(monkeypatch, event):
    """内側tool IDで圧縮を追跡し、成功・失敗のPostで解除する。"""
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    observed = []
    monkeypatch.setattr(function_hook_requests, "enqueue", lambda *args, **kwargs: observed.append(args))
    monkeypatch.setattr(background_tasks.time, "time", lambda: 100)
    payload = {
        "session_id": "bridge",
        "tool_name": "Bash",
        "tool_use_id": "repl_actual-input",
        "tool_input": {"command": "atk agents wait", "timeout": 120000},
        "cwd": "",
    }
    background_tasks.observe_repl_bash(payload)
    posttooluse.main(json.dumps({**payload, "hook_event_name": event, "tool_response": {"stdout": "", "interrupted": False}}))
    assert observed == [
        ("bridge", "repl_bash_started", {"id": "repl_actual-input", "command": "atk agents wait", "expires": 225}),
        ("bridge", "background_complete", {"id": "repl_actual-input"}),
    ]


@pytest.mark.parametrize(
    "changes",
    [{"tool_use_id": "toolu_regular"}, {"agent_id": "child"}, {"tool_input": {"command": "atk agents wait", "timeout": False}}],
)
def test_repl_observation_rejects_other_actor_and_invalid_lifetime(monkeypatch, changes):
    """通常のツールID、子の呼出し、不正な期限をREPL待機にしない。"""
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    observed = []
    monkeypatch.setattr(function_hook_requests, "enqueue", lambda *args, **kwargs: observed.append(args))
    background_tasks.observe_repl_bash(
        {
            "session_id": "bridge",
            "tool_name": "Bash",
            "tool_use_id": "repl_actual-input",
            "tool_input": {"command": "atk agents wait", "timeout": 120000},
            **changes,
        }
    )
    assert not observed


def test_background_command_is_recorded_while_another_hook_holds_an_answered_request(monkeypatch):
    base = function_hook_requests.state_path("bridge", "ui-request")
    base.parent.mkdir(parents=True, exist_ok=True)
    held, _ = function_hook_requests.enqueue("bridge", "background_snapshot", {"ids": []})
    function_hook_requests.request_path("bridge", "ui-response", held).write_text("{}", encoding="utf-8")

    def deny(path, missing_ok=False):
        del missing_ok
        raise PermissionError(13, "別のプロセスが使用中", str(path))

    monkeypatch.setattr(pathlib.Path, "unlink", deny)
    posttooluse.main(
        json.dumps(
            {
                "session_id": "bridge",
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "cwd": "",
                "tool_input": {"command": "atk agents wait", "run_in_background": True},
                "tool_response": {"backgroundTaskId": "background-id"},
            }
        )
    )
    operations = [json.loads(path.read_text(encoding="utf-8"))["operation"] for path in base.parent.glob(f"{base.stem}-*.txt")]
    assert "background_task" in operations
