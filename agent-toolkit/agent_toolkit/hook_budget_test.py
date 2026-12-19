import json
import os
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit._atk.loop import orchestrator_identity
from agent_toolkit._common import session_state
from agent_toolkit._hooks import work_contract

_HOOK = pathlib.Path(__file__).resolve().parent / "hook.py"
# 2026-11-23のBash lsの実測はPreToolUse 230件、PostToolUse 231件
# （活動記録と`managed_temp`の読込から登録簿本体の読込を外した後）。
# 予算を引き上げる変更は、増えた依存と必要な理由をここへ記録する。
_MODULE_BUDGETS = {"PreToolUse": 250, "PostToolUse": 250, "UserPromptSubmit": 410, "Stop": 480}
# 登録簿の本体と期限掃引は、登録簿の照会と一時領域の回収だけが使う。通常のツール呼び出しの活動記録は、
# 定義元の`process_identity`だけでホスト祖先を記録する。
_UNUSED_ON_PLAIN_CALLS = (
    "agent_toolkit._common.session_registry",
    "agent_toolkit._atk.managed_temp.sweep",
    "agent_toolkit._common.correction_evidence",
)
_UNUSED_ON_PLAIN_USER_PROMPT = (
    "agent_toolkit._atk.config",
    "agent_toolkit._atk.weekly_schedule",
    "agent_toolkit._atk.research_sources",
)


def _loaded_modules(
    tmp_path: pathlib.Path, arguments: list[str], payload: dict, variables: dict[str, str] | None = None
) -> list[str]:
    # 実際のhookの起動と同じく、試験の実行が子へ足す読込（PYTHONPATH経由の計測など）を外して数える。  pyfltr: allow-comment
    environment = {
        name: value for name, value in os.environ.items() if name != "PYTHONPATH" and not name.startswith("TESTSCOPE_")
    }
    environment.update(XDG_STATE_HOME=str(tmp_path / "state"), XDG_CACHE_HOME=str(tmp_path / "cache"), **(variables or {}))
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-X", "importtime", str(_HOOK), *arguments],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=environment,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return [line.rsplit("|", 1)[-1].strip() for line in result.stderr.splitlines() if line.startswith("import time:")]


def _assert_within_budget(event: str, modules: list[str]) -> None:
    assert "pydantic" not in modules
    assert [name for name in _UNUSED_ON_PLAIN_CALLS if name in modules] == []
    budget = _MODULE_BUDGETS[event]
    assert len(modules) <= budget, f"{event}の読込{len(modules)}件が予算{budget}件を超えた"


_SESSION = "00000000-0000-4000-8000-000000000001"


def _conversation(kind: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, dict[str, str]]:
    """会話の種類ごとの、フックの入力と環境変数。

    どの種類も1回の操作ごとにフックが動くため、同じ予算を守る。  pyfltr: allow-comment
    """
    payload = {"session_id": _SESSION, "transcript_path": str(tmp_path / "none.jsonl"), "cwd": str(tmp_path)}
    if kind == "interactive":
        return payload, {}
    # 登録簿の照会は最初のツール呼び出しの1回だけで、以後は記録した結果を使う。  pyfltr: allow-comment
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    session_state.update_state(_SESSION, lambda state: {**state, work_contract.DELEGATED_LAUNCH_KEY: {}})
    variables = {"AGENT_TOOLKIT_DELEGATED_SESSION": "1", "AGENT_TOOLKIT_OWNER_SESSION": "00000000-0000-4000-8000-000000000002"}
    if kind == "orchestrator":
        payload["cwd"] = str(orchestrator_identity.orchestrator_cwd())
    if kind == "codex":
        payload["turn_id"] = "00000000-0000-7000-8000-000000000003"
        variables["CODEX_THREAD_ID"] = _SESSION
    return payload, variables


_CONVERSATIONS = ("interactive", "delegated", "orchestrator", "codex")


@pytest.mark.skipif(os.name == "nt", reason="読込数の予算はLinuxの実測で定める")
@pytest.mark.parametrize("kind", _CONVERSATIONS)
@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
def test_plain_command_hook_stays_within_module_budget(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, event: str, kind: str
) -> None:
    conversation, variables = _conversation(kind, tmp_path, monkeypatch)
    payload = {
        **conversation,
        "hook_event_name": event,
        "tool_name": "Bash",
        "tool_input": {"command": "ls", "description": "List"},
    }
    if event == "PostToolUse":
        payload["tool_response"] = {"stdout": "a", "stderr": "", "interrupted": False}
    modules = _loaded_modules(tmp_path, [event.lower()], payload, variables)
    if event == "PreToolUse":
        assert "agent_toolkit._hooks.stop_session" not in modules
        assert "agent_toolkit._hooks.message_format" not in modules
    else:
        assert "agent_toolkit._common.task_documents" not in modules
        assert "agent_toolkit._common.effort" not in modules
    _assert_within_budget(event, modules)


@pytest.mark.skipif(os.name == "nt", reason="読込数の予算はLinuxの実測で定める")
@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
def test_antigravity_plain_command_hook_stays_within_module_budget(tmp_path: pathlib.Path, event: str) -> None:
    """agyの通常のコマンド実行のPre・PostToolUseも、Claude Codeと同じ予算と読まない依存の制約を守る。"""
    call: dict[str, object] = {"name": "run_command", "args": {"CommandLine": "ls"}}
    if event == "PostToolUse":
        call["result"] = '{"stdout":"a"}'
    payload = {
        "conversationId": "00000000-0000-4000-8000-000000000001",
        "workspacePaths": [str(tmp_path)],
        "transcriptPath": str(tmp_path / "transcript.jsonl"),
        "toolCall": call,
    }
    _assert_within_budget(event, _loaded_modules(tmp_path, ["antigravity", event], payload))


@pytest.mark.skipif(os.name == "nt", reason="読込数の予算はLinuxの実測で定める")
@pytest.mark.parametrize("kind", _CONVERSATIONS)
def test_plain_user_prompt_and_stop_stay_within_module_budget(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    conversation, variables = _conversation(kind, tmp_path, monkeypatch)
    prompt_payload = {
        **conversation,
        "hook_event_name": "UserPromptSubmit",
        "prompt": "hello",
    }
    prompt_modules = _loaded_modules(tmp_path, ["user_prompt_submit"], prompt_payload, variables)
    assert [name for name in _UNUSED_ON_PLAIN_USER_PROMPT if name in prompt_modules] == []
    prompt_budget = _MODULE_BUDGETS["UserPromptSubmit"]
    assert len(prompt_modules) <= prompt_budget, f"UserPromptSubmitの読込{len(prompt_modules)}件が予算{prompt_budget}件を超えた"

    stop_payload = {
        **conversation,
        "hook_event_name": "Stop",
        "last_assistant_message": "確認しました。",
        "stop_hook_active": False,
    }
    stop_modules = _loaded_modules(tmp_path, ["stop"], stop_payload, variables)
    stop_budget = _MODULE_BUDGETS["Stop"]
    assert len(stop_modules) <= stop_budget, f"Stopの読込{len(stop_modules)}件が予算{stop_budget}件を超えた"
