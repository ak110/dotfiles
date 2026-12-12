"""Stopが質問・完遂・送達の意味判断をエージェント向け文書へ委ねる契約。"""

import json

import pytest

from agent_toolkit._hooks import stop
from agent_toolkit._testing.helpers import _write_transcript


@pytest.mark.parametrize("text", ["### 機能が足りないのか？", "不明点があれば教えてください。", "次はどちらにするか？"])
def test_stop_leaves_question_meaning_to_agent(tmp_path, monkeypatch, text):
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    trace = _write_transcript(tmp_path, [{"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}])
    result = stop.evaluate(json.dumps({"session_id": "semantic-boundary", "transcript_path": str(trace)}))
    assert result.get("decision") != "block"


@pytest.mark.parametrize("scenario", ["language", "complete"])
def test_codex_stop_returns_nonblocking_diagnostics(monkeypatch, capsys, scenario):
    for name in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION"):
        monkeypatch.delenv(name, raising=False)
    sid = f"codex-{scenario}"
    message = "The work is complete." if scenario == "language" else "完了した。"
    payload = {"session_id": sid, "turn_id": "turn", "last_assistant_message": message}
    assert stop.main(json.dumps(payload)) == 0
    output = capsys.readouterr()
    assert not output.err
    result = json.loads(output.out)
    if scenario == "complete":
        assert not result
    else:
        assert "decision" not in result
        assert result["systemMessage"]
    assert "hookSpecificOutput" not in result
    assert "continue" not in result


@pytest.mark.parametrize("runtime", ("claude", "codex", "agy"))
@pytest.mark.parametrize("task_type", (None, "Agent", "Bash", "MCP"))
@pytest.mark.parametrize("active", [False, True])
def test_stop_language_distinguishes_pending_async_work(tmp_path, monkeypatch, runtime, task_type, active):
    """途中待機の免除はClaudeだけに限り、他ホストの完了本文を保護する。"""
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("response_language_advisor",))
    monkeypatch.setattr(stop, "CODEX_CHECK_MODULE_NAMES", ("response_language_advisor",))
    payload: dict[str, object] = {
        "session_id": tmp_path.name,
        "background_tasks": [] if task_type is None else [{"type": task_type, "id": "pending-task"}],
        "last_assistant_message": "The work is complete.",
        "stop_hook_active": active,
    }
    if runtime == "codex":
        payload["turn_id"] = "turn"
    elif runtime == "agy":
        payload["runtime"] = "agy"
    result = stop.evaluate(json.dumps(payload))
    assert "decision" not in result
    assert ("response-language" in str(result.get("systemMessage"))) is (runtime != "claude" or task_type is None)
    payload["agent_id"] = "child"
    assert "response-language" not in str(stop.evaluate(json.dumps(payload)).get("systemMessage"))


def test_reported_background_wait_is_not_language_blocked(tmp_path, monkeypatch):
    """背景Bashを待つ実際の報告文を、待機を終える指示へ読み替えない。"""
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ("response_language_advisor",))
    payload: dict[str, object] = {
        "session_id": tmp_path.name,
        "background_tasks": [{"type": "Bash", "id": "bkfu06g1l"}],
        "last_assistant_message": "The background wait (bkfu06g1l) is running; I'll pick up results when it completes.",
    }
    assert "response-language" not in str(stop.evaluate(json.dumps(payload)).get("systemMessage"))


@pytest.mark.parametrize("codex", [False, True])
def test_stop_requests_one_correction_for_action_offer(monkeypatch, codex):
    for name in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION"):
        monkeypatch.delenv(name, raising=False)
    payload = {
        "session_id": "action-offer",
        "last_assistant_message": (
            "いまの再発対策は、オーケストレーターがその場で決めた運用にとどまっています。（中略）"
            "この仕組みについては、まだ作業項目を作っていません。\nこの仕組みを作業項目（AWI）として登録しますか？"
        ),
    }
    if codex:
        payload["turn_id"] = "turn"
    result = stop.evaluate(json.dumps(payload))
    assert result["decision"] == "block"
    assert "回答不要" in str(result["reason"])
    for extra in ({"stop_hook_active": True}, {"agent_id": "child"}):
        assert "decision" not in stop.evaluate(json.dumps(payload | extra))


@pytest.mark.parametrize(
    "message",
    [
        "> あなたに判断してほしいこと",
        "「登録しますか？」と聞かれた。\n```\n決めてください。\n```",
        "必要なら、登録しますか？と尋ねます。",
        "何を登録しますか？ いいえ、何も登録しません。",
        "軽量化を提案します。",
        "外部への公開を許可しますか？",
        "削除を承認してよいですか？",
        "希望する表示名は何ですか？",
        "通知先はどのアドレスにしますか？",
        "**Q1** - **公開範囲**: 公開してよい範囲を選択してください。",
    ],
)
def test_stop_allows_reports_and_required_questions(monkeypatch, message):
    for name in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION"):
        monkeypatch.delenv(name, raising=False)
    result = stop.evaluate(json.dumps({"session_id": "allowed-request", "last_assistant_message": message}))
    assert "decision" not in result
