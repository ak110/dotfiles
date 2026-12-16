"""Codexの公開停止入力から非遮断の言語警告までを確かめる。 pyfltr: allow-comment"""

import json

import pytest

from agent_toolkit._atk import agents_exit_session
from agent_toolkit._hooks import (
    posttooluse,
    pretooluse,
    response_language_advisor,
    stop,
    subagent_stop_advisor,
    user_prompt_submit,
)


@pytest.mark.parametrize("entrypoint", ["parent", "child"])
def test_codex_completion_rewrites_explanation_and_preserves_material(entrypoint, capsys, monkeypatch):
    monkeypatch.setattr(stop, "CODEX_CHECK_MODULE_NAMES", ("response_language_advisor",))
    payload: dict[str, object] = {
        "session_id": "language-probe",
        "turn_id": "turn",
        "last_assistant_message": '```json\n[{"retain":"基準の기준의所有位置"}]\n```',
    }

    def invoke():
        raw = json.dumps(payload, ensure_ascii=False)
        if entrypoint == "parent":
            return stop.evaluate(raw)
        assert subagent_stop_advisor.main(raw) == 0
        output = capsys.readouterr().out
        return json.loads(output) if output else {}

    blocked = invoke()
    if entrypoint == "child":
        assert not blocked
        return
    assert "decision" not in blocked
    reason = blocked["systemMessage"]
    assert isinstance(reason, str)
    for expected in ("基準の기준의所有位置", "次の説明は日本語", "書き直しや再出力は不要"):
        assert expected in reason
    assert "…" not in reason
    original_report = payload["last_assistant_message"]
    payload["stop_hook_active"] = True
    continuing = invoke()
    assert "decision" not in continuing
    assert "次の説明は日本語" in continuing["systemMessage"]
    assert payload["last_assistant_message"] == original_report
    payload["stop_hook_active"] = False
    payload["last_assistant_message"] = '```json\n[{"retain":"基準の所有位置。引用は「기준의」。"}]\n```'
    assert "decision" not in invoke()
    payload["last_assistant_message"] = "説明の기준의混入"
    payload["stop_hook_active"] = True
    assert "decision" not in invoke()


@pytest.mark.parametrize("payload", [{}, [], {"turn_id": "t", "last_assistant_message": None}])
def test_unavailable_or_other_host_input_is_not_blocked(payload):
    assert response_language_advisor.evaluate(json.dumps(payload)) == ("", "")


@pytest.mark.parametrize("event", [pretooluse.main, posttooluse.main, user_prompt_submit.main])
@pytest.mark.parametrize("active", [False, True])
def test_claude_stop_defers_language_advice_until_the_next_event(tmp_path, capsys, monkeypatch, event, active):
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("response_language_advisor",))
    payload = {"session_id": tmp_path.name, "cwd": str(tmp_path)}
    stopped = stop.evaluate(
        json.dumps(
            {
                **payload,
                "stop_hook_active": active,
                "background_tasks": [{"type": "Bash", "id": "pending-task"}],
                "last_assistant_message": "The investigation will resume when the background task finishes.",
            }
        )
    )
    assert "decision" not in stopped and "additionalContext" not in str(stopped)
    capsys.readouterr()
    next_event = json.dumps(
        {**payload, "tool_name": "Read", "tool_input": {"file_path": str(tmp_path / "notes.md")}, "prompt": "続けてください。"}
    )
    assert event(next_event) == 0
    first = capsys.readouterr().out
    assert "additionalContext" in first and "response-language-followup" in first and "次の回答" in first
    assert event(next_event) == 0
    assert "response-language-followup" not in capsys.readouterr().out


def test_language_followup_shows_the_repeat_count_on_the_second_occurrence(tmp_path, capsys, monkeypatch):
    """処置されないまま同じ会話で再び届く言語の追送は、回数と未処置を示す。  pyfltr: allow-comment"""
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("response_language_advisor",))
    payload = {"session_id": tmp_path.name, "cwd": str(tmp_path)}
    stop_input = json.dumps(
        {
            **payload,
            "background_tasks": [{"type": "Bash", "id": "pending-task"}],
            "last_assistant_message": "The investigation will resume when the background task finishes.",
        }
    )
    next_event = json.dumps({**payload, "tool_name": "Read", "tool_input": {"file_path": str(tmp_path / "notes.md")}})
    outputs = []
    for _ in range(2):
        stop.evaluate(stop_input)
        capsys.readouterr()
        assert pretooluse.main(next_event) == 0
        outputs.append(capsys.readouterr().out)
    assert "response-language-followup" in outputs[0] and "回目" not in outputs[0]
    assert "この原因の警告は2回目" in outputs[1] and "処置を確認できない" in outputs[1]
    stop.evaluate(
        json.dumps({**payload, "last_assistant_message": "調査の結果を日本語でまとめました。原因は設定の読み違いです。"})
    )
    stop.evaluate(stop_input)
    capsys.readouterr()
    assert pretooluse.main(next_event) == 0
    third = capsys.readouterr().out
    assert "3回目" in third and "処置したが" in third and "処置を確認できない" not in third, "日本語の応答を処置として扱う"


@pytest.mark.parametrize("actor", ["main", "subagent", "delegated", "owner", "codex"])
def test_recovery_preserves_delegated_return_contract(actor, monkeypatch):
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    payload = {"last_assistant_message": "The task completed successfully."}
    if actor == "subagent":
        payload["agent_id"] = "child"
    elif actor == "delegated":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    elif actor == "owner":
        monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "parent")
    elif actor == "codex":
        payload["turn_id"] = "turn"
    decision, reason = response_language_advisor.evaluate(json.dumps(payload))
    if actor in {"subagent", "delegated", "owner"}:
        assert (decision, reason) == ("", "")
        return
    assert decision == "notify_user"
    assert "…" not in reason
    assert "書き直しや再出力は不要" in reason


@pytest.mark.parametrize("delegated", ["0", "1"])
@pytest.mark.parametrize("child", [False, True])
def test_claude_english_completion_rewrites_once(delegated, child, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", delegated)
    payload: dict[str, object] = {"last_assistant_message": "The work is complete."}
    if child:
        payload["agent_id"] = "child"
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("response_language_advisor",))
    raw = json.dumps(payload)
    if child:
        assert subagent_stop_advisor.main(raw) == 0
        output = capsys.readouterr().out
        blocked = json.loads(output) if output else {}
    else:
        blocked = stop.evaluate(raw)
    if delegated == "1" or child:
        assert not blocked
        return
    assert "decision" not in blocked
    reason = blocked["systemMessage"]
    assert isinstance(reason, str)
    assert "書き直しや再出力は不要" in reason
    assert reason.count("判定できない") == 1
    assert "`Now`" not in reason and "`Next`" not in reason
    payload["stop_hook_active"] = True
    assert response_language_advisor.evaluate(json.dumps(payload))[0] == "notify_user"


@pytest.mark.parametrize("codex", [False, True])
@pytest.mark.parametrize("marker_body", ["ready", "consumed", None])
def test_stop_language_follows_user_delivery_path(tmp_path, monkeypatch, marker_body, codex):
    """待機対象のないStopでは、送達ツールの準備状態によらず最終本文を判定する。"""
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    marker = tmp_path / "marker.txt"
    if marker_body is not None:
        marker.write_text(marker_body, encoding="utf-8")
    monkeypatch.setattr(agents_exit_session, "function_hook_paths", lambda _session: (marker, tmp_path / "request.txt"))
    payload: dict[str, object] = {"session_id": "delivery-path", "last_assistant_message": "The work is complete."}
    if codex:
        payload["turn_id"] = "turn"
    monkeypatch.setattr(stop, "CODEX_CHECK_MODULE_NAMES" if codex else "CHECK_MODULE_NAMES", ("response_language_advisor",))
    warned = stop.evaluate(json.dumps(payload))
    assert "decision" not in warned and "日本語" in str(warned["systemMessage"])
    payload["stop_hook_active"] = True
    continuing = stop.evaluate(json.dumps(payload))
    assert "decision" not in continuing and "日本語" in str(continuing["systemMessage"])
    for active in (False, True):
        payload["stop_hook_active"] = active
        for text in ("作業が完了した。", "…", "> The work is complete.\n`response_language_advisor.py` を確認した。"):
            payload["last_assistant_message"] = text
            stopped = stop.evaluate(json.dumps(payload))
            assert "decision" not in stopped and "書き直しや再出力は不要" not in str(stopped)
    payload["agent_id"] = "child"
    payload["last_assistant_message"] = "The work is complete."
    assert response_language_advisor.evaluate(json.dumps(payload)) == ("", "")


@pytest.mark.parametrize("outcome", ["success", "failure", "missing", "previous-turn", "codex"])
def test_language_notice_recommends_only_unsent_results(tmp_path, monkeypatch, outcome):
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    records = [
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "send-1",
                        "name": "mcp__plugin_agent-toolkit_agents_server__send_to_user",
                        "input": {"message": "作業が完了した。"},
                    }
                ],
            },
        },
    ]
    if outcome != "missing":
        records.append(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "send-1",
                            "is_error": outcome == "failure",
                        }
                    ],
                },
            }
        )
    if outcome == "previous-turn":
        records.append(
            {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": "新しい依頼です。"}}
        )
    path = tmp_path / "transcript.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    payload = {
        "session_id": "delivered-language",
        "transcript_path": str(path),
        "last_assistant_message": "The work is complete.",
        **({"turn_id": "codex-turn"} if outcome == "codex" else {}),
    }
    decision, reason = response_language_advisor.evaluate(json.dumps(payload))
    assert decision == "notify_user"
    if outcome == "success":
        assert "次の回答は通常のテキストで日本語で書いてください" in reason
        assert "途中で送った内容は翻訳や要約で繰り返さず" in reason
        assert "`send_to_user`" not in reason and "…" not in reason
        payload["last_assistant_message"] = "追加の検証結果を確認しました。"
        assert response_language_advisor.evaluate(json.dumps(payload)) == ("", "")
    else:
        assert "次の説明は日本語で" in reason and "書き直しや再出力は不要" in reason
