"""送達後の終了応答と、未送達の本文への切替をStop入力で確かめる。"""

import json
import pathlib

import pytest

from agent_toolkit._common import session_state, uwi_watch
from agent_toolkit._hooks import delivered_repost_gate, stop
from agent_toolkit._hooks.pretooluse import dispatch

_SEND_TO_USER = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
_HUMAN = {"type": "user", "origin": {"kind": "human"}, "message": {"content": "進捗を教えて"}}
_SEND_NOTICE = {
    "type": "attachment",
    "attachment": {
        "type": "hook_additional_context",
        "hookEvent": "UserPromptSubmit",
        "hookName": "prompt.submit",
        "content": ['<atk-auto source="send-to-user-contract" kind="notice">\n送達の案内\n</atk-auto>'],
    },
}
_TASK_NOTIFICATION = {"type": "user", "isMeta": True, "message": {"content": "<task-notification>完了</task-notification>"}}

_COMPACT = [
    {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"},
    {
        "type": "user",
        "isCompactSummary": True,
        "message": {"content": "This session is being continued from a previous conversation."},
    },
]
_SEND = {
    "type": "assistant",
    "message": {"content": [{"type": "tool_use", "id": "s1", "name": _SEND_TO_USER, "input": {"message": "進捗は順調です。"}}]},
}


def _call(name: str, identifier: str, inputs: dict) -> dict:
    block = {"type": "tool_use", "id": identifier, "name": name, "input": inputs}
    return {"type": "assistant", "message": {"content": [block]}}


def _result(identifier: str = "s1", *, error: bool = False, content: str | None = None) -> dict:
    block = {
        "type": "tool_result",
        "tool_use_id": identifier,
        "content": content if content is not None else ("対応画面なし" if error else "表示した"),
        "is_error": error,
    }
    return {"type": "user", "message": {"content": [block]}}


def _text(text: str) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


@pytest.fixture(autouse=True)
def _main_session(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AGENT_TOOLKIT_DELEGATED_SESSION",
        "AGENT_TOOLKIT_OWNER_SESSION",
        "AGENT_TOOLKIT_HANDOFF_PATH",
        "AGENT_TOOLKIT_RUN_SKILL_ID",
    ):
        monkeypatch.delenv(name, raising=False)


def _stop(entries: list[dict], tmp_path: pathlib.Path, **extra: object) -> stop.StopHookResult:
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries), encoding="utf-8")
    return stop.evaluate(json.dumps({"session_id": "repost-gate", "transcript_path": str(path), **extra}))


@pytest.mark.parametrize(
    "earlier",
    [[], [_SEND], [_SEND, _result("other")], [_SEND, _result(error=True)], [_SEND, _result()]],
    ids=["no-send", "no-result", "unrelated-result", "failed-delivery", "successful-delivery"],
)
def test_final_text_needs_no_delivery(earlier: list[dict], tmp_path: pathlib.Path) -> None:
    body = "検証が終わりました。失敗はありません。"
    work = _call("Bash", "run-test", {"command": "pytest"})
    entries = [_HUMAN, _SEND_NOTICE, *earlier, work, _result("run-test"), _text(body)]
    assert _stop(entries, tmp_path, last_assistant_message=body) == {"terminalSequence": "\a"}


@pytest.mark.parametrize(
    "body",
    [
        "進捗は順調です。検証も通りました。",
        "> 進捗は順調です。\n次の検証に進みます。",
        "進捗は順調です",
    ],
)
def test_literal_repost_after_delivery_does_not_block(body: str, tmp_path: pathlib.Path) -> None:
    result = _stop([_HUMAN, _SEND, _result(), _text(body)], tmp_path)
    assert result.get("decision") != "block"


_QUESTION = _call("AskUserQuestion", "q", {"questions": [{"question": "文体は？"}]})
_ANSWER = {
    "type": "user",
    "message": {"content": [{"type": "tool_result", "tool_use_id": "q", "content": ""}]},
    "toolUseResult": {"questions": [{"question": "文体は？"}], "answers": {"文体は？": "敬体"}, "annotations": {}},
}
_REJECTED = {
    **_result("q", error=True, content="The user doesn't want to proceed with this tool use."),
    "toolUseResult": "User rejected tool use",
}


@pytest.mark.parametrize("preface", [False, True])
@pytest.mark.parametrize("closing", ["", "…"])
@pytest.mark.parametrize(
    "after_question",
    [
        [],
        [{**_REJECTED, "toolDenialKind": "user-rejected"}],
        [{**_result("q", error=True, content="[Request interrupted by user for tool use]"), "toolDenialKind": "interrupted"}],
        [_REJECTED],
        [_result("other")],
    ],
    ids=["pending", "rejected", "interrupted", "rejected-without-kind", "unrelated-result"],
)
def test_stop_while_waiting_for_answer(preface: bool, closing: str, after_question: list[dict], tmp_path: pathlib.Path) -> None:
    entries = [_HUMAN]
    if preface:
        entries.extend([_SEND, _result()])
    entries.extend([_QUESTION, *after_question])
    if closing:
        entries.append(_text(closing))
    result = _stop(entries, tmp_path, last_assistant_message=closing)
    assert "decision" not in result
    assert "user_response_advisor" not in result.get("hookSpecificOutput", {}).get("additionalContext", "")


@pytest.mark.parametrize("preface", [False, True])
@pytest.mark.parametrize("answer", [_ANSWER, _result("q", content="敬体")])
def test_answer_requires_a_response_after_the_question(preface: bool, answer: dict, tmp_path: pathlib.Path) -> None:
    request = {**_HUMAN, "message": {"content": "文体を確認して読書会の案内を作成して"}}
    entries = [request, *([_SEND, _result()] if preface else []), _QUESTION, answer, _text("…")]
    result = _stop(entries, tmp_path, last_assistant_message="…")
    assert "decision" not in result
    assert "user_response_advisor" in result["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    "followup,closing",
    [
        ([], "読書会への参加をお願いします。"),
        ([_call(_SEND_TO_USER, "s2", {"message": "読書会への参加をお願いします。"}), _result("s2")], "…"),
        ([_call("AskUserQuestion", "q2", {"questions": [{"question": "何時に開始しますか？"}]})], ""),
    ],
    ids=["body", "delivery", "next-question"],
)
def test_visible_response_or_new_question_after_an_answer(followup: list[dict], closing: str, tmp_path: pathlib.Path) -> None:
    entries = [_HUMAN, _QUESTION, _ANSWER, *followup]
    if closing:
        entries.append(_text(closing))
    result = _stop(entries, tmp_path, last_assistant_message=closing)
    assert "decision" not in result
    assert "user_response_advisor" not in result.get("hookSpecificOutput", {}).get("additionalContext", "")


@pytest.mark.parametrize(
    "after_question",
    [
        [{**_result("q", error=True, content="PreToolUse:AskUserQuestion hook error"), "toolDenialKind": "permission-rule"}],
        [_result("q", error=True, content="<tool_use_error>Error: No such tool available: AskUserQuestion</tool_use_error>")],
        [_HUMAN],
        [_call("AskUserQuestion", "q2", {"questions": [{"question": "開催日は？"}]}), _result("q2")],
    ],
    ids=["hook-blocked", "tool-unavailable", "new-prompt", "latest-question-answered"],
)
def test_question_does_not_cover_unanswered_prompt(after_question: list[dict], tmp_path: pathlib.Path) -> None:
    result = _stop([_HUMAN, _QUESTION, *after_question, _text("…")], tmp_path, last_assistant_message="…")
    assert "decision" not in result
    assert "user_response_advisor" in result["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    "body", ["", "送信しました。", "受付番号S-38", "予算優先で進めます。", "担当の工程は完了しました。次に検証します。"]
)
def test_non_repost_is_not_blocked_after_delivery(body: str, tmp_path: pathlib.Path) -> None:
    entries = [_HUMAN, _SEND, _result(), _QUESTION, _ANSWER, _text(body)]
    assert _stop(entries, tmp_path, last_assistant_message=body).get("decision") != "block"


def test_failed_final_delivery_after_progress_can_fall_back_to_text(tmp_path: pathlib.Path) -> None:
    report = "検証が終わりました。失敗はありません。"
    send = _call(_SEND_TO_USER, "s2", {"message": report})
    failed = [_HUMAN, _SEND, _result(), send, _result("s2", error=True)]
    english = "The work is complete."
    reason = _stop([*failed, _text(english)], tmp_path, last_assistant_message=english)["systemMessage"]
    assert 'source="response-language"' in reason and "delivered_repost_gate" not in reason
    result = _stop([*failed, _text(report)], tmp_path, last_assistant_message=report)
    assert "decision" not in result
    repeated = "進捗は順調です。" + report
    result = _stop([*failed, _text(repeated)], tmp_path, last_assistant_message=repeated)
    assert result.get("decision") != "block"
    result = _stop([*failed, _HUMAN, _text(repeated)], tmp_path, last_assistant_message=repeated)
    assert "decision" not in result


@pytest.mark.parametrize("command", ["goal", "restart"])
@pytest.mark.parametrize("sent_in_current_turn", [False, True])
def test_originless_command_starts_its_own_delivery_turn(
    command: str, sent_in_current_turn: bool, tmp_path: pathlib.Path
) -> None:
    command_input = {
        "type": "user",
        "promptId": "new-prompt",
        "message": {
            "content": f"<command-name>/{command}</command-name>\n"
            f"<command-message>{command}</command-message>\n<command-args>進捗を教えて</command-args>"
        },
    }
    entries = [_HUMAN, _SEND_NOTICE, _SEND, _result(), command_input]
    if sent_in_current_turn:
        entries += [_SEND, _result()]
    body = "進捗は順調です。"
    result = _stop([*entries, _text(body)], tmp_path, last_assistant_message=body)
    assert "decision" not in result


@pytest.mark.parametrize(
    "extra",
    [
        {"isMeta": True},
        {"isSidechain": True},
        {"type": "system", "subtype": "local_command"},
        {"origin": {"kind": "machine"}},
        {"message": {"content": "機械側の通知"}},
    ],
)
def test_machine_command_record_does_not_reset_delivery(extra: dict, tmp_path: pathlib.Path) -> None:
    """機械側のコマンド記録やpromptIdの変化で、同じターンの送達を消さない。"""
    command = {
        "type": "user",
        "promptId": "machine-prompt",
        "message": {
            "content": "<command-name>/goal</command-name>\n"
            "<command-message>goal</command-message>\n<command-args>続けて</command-args>"
        },
        **extra,
    }
    body = "進捗は順調です。"
    result = _stop([_HUMAN, _SEND_NOTICE, _SEND, _result(), command, _text(body)], tmp_path, last_assistant_message=body)
    assert result.get("decision") != "block"


@pytest.mark.parametrize(
    "entries",
    [
        [_HUMAN, _SEND_NOTICE, _text("…"), _TASK_NOTIFICATION],
        [_HUMAN, _SEND_NOTICE, _SEND, _result(), _text("…"), *_COMPACT],
        [_HUMAN, _SEND_NOTICE, _SEND, _result(), _text("…"), _TASK_NOTIFICATION],
        [_HUMAN, _SEND_NOTICE, _SEND, _result(error=True), _text("失敗の報告。"), _TASK_NOTIFICATION],
    ],
    ids=["task-notification", "after-compaction", "earlier-turn-delivered", "earlier-turn-failed"],
)
def test_final_text_after_notification_or_compaction(entries: list[dict], tmp_path: pathlib.Path) -> None:
    body = "完了した処理を報告する。"
    assert "decision" not in _stop([*entries, _text(body)], tmp_path, last_assistant_message=body)


@pytest.mark.parametrize("sent_in_current_turn", [False, True])
def test_queued_image_caption_starts_a_distinct_delivery_turn(sent_in_current_turn: bool, tmp_path: pathlib.Path) -> None:
    queued = {
        "type": "attachment",
        "attachment": {
            "type": "queued_command",
            "origin": {"kind": "human"},
            "prompt": [{"type": "text", "text": "この画面は？"}, {"type": "image", "source": {"data": "aW1hZ2U="}}],
        },
    }
    entries = [_HUMAN, _SEND_NOTICE, _SEND, _result(), queued]
    if sent_in_current_turn:
        entries.extend([_call(_SEND_TO_USER, "s2", {"message": "画面の説明です。"}), _result("s2")])
    body = "画面の説明です。"
    result = _stop([*entries, _text(body)], tmp_path, last_assistant_message=body)
    assert "decision" not in result


def test_repost_after_delivery_in_a_later_turn_does_not_block(tmp_path: pathlib.Path) -> None:
    body = "進捗は順調です。"
    entries = [_HUMAN, _SEND_NOTICE, _text("…"), _TASK_NOTIFICATION, _SEND, _result(), _text(body)]
    result = _stop(entries, tmp_path, last_assistant_message=body)
    assert result.get("decision") != "block"


def _response(identifier: str, *entries: dict) -> list[dict]:
    return [{**entry, "message": {**entry["message"], "id": identifier}} for entry in entries]


@pytest.mark.parametrize("body", ["発話の理解", "Now …"])
def test_pretooluse_notifies_once_per_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], body: str
) -> None:
    monkeypatch.setattr(session_state, "state_path", lambda _, *, state_root=None: (state_root or tmp_path) / "state.json")
    path = tmp_path / "transcript.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(entry)
            for entry in [
                _SEND_NOTICE,
                _HUMAN,
                *_response("m1", _text(body), *(_call("Read", f"t{i}", {}) for i in range(5))),
                *_response("m2", _call("Read", "t5", {}), _text(body)),
            ]
        ),
        encoding="utf-8",
    )
    for tool_use_id, expected in [("t4", True), ("t0", False), ("t5", False)]:
        payload = {
            "session_id": "delivery-progress",
            "tool_name": "Read",
            "tool_use_id": tool_use_id,
            "transcript_path": str(path),
            "cwd": str(tmp_path),
        }
        assert dispatch.main(json.dumps(payload)) == 0
        stdout = capsys.readouterr().out
        output = json.loads(stdout)["hookSpecificOutput"] if stdout else {}
        assert "permissionDecision" not in output
        context = output.get("additionalContext", "")
        assert ("`send_to_user` で送り、最後の回答は通常のテキスト" in context) is expected
        assert body not in context


@pytest.mark.parametrize(
    ("prefix", "response", "extra", "expected"),
    [
        ([], _text("Now …"), {}, True),
        ([], _text("  "), {}, False),
        ([], _call(_SEND_TO_USER, "delivery", {"message": "Now …"}), {}, False),
        ([], {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "Now …"}]}}, {}, False),
        ([], _text("Now …"), {"agent_id": "delegate"}, False),
        ([], _text("Now …"), {"turn_id": "codex"}, False),
        ([], _text("Now …"), {"runtime": "agy"}, False),
        ([_SEND, _result(error=True)], _text("Now …"), {}, False),
        ([_SEND, _result(error=True), _result("unrelated"), _SEND], _text("Now …"), {}, False),
        ([_SEND, _result(error=True), _SEND, _result()], _text("Now …"), {}, True),
        ([_SEND, _result(error=True), _HUMAN], _text("Now …"), {}, True),
        ([_SEND, _result(error=True), _TASK_NOTIFICATION], _text("Now …"), {}, True),
        ([_SEND, _result(error=True), *_COMPACT], _text("Now …"), {}, True),
        ([], _text("Now …"), {"tool_use_id": "missing"}, False),
        ([], _text("Now …"), {"tool_use_id": "repl_tool"}, False),
    ],
)
def test_pretooluse_delivery_state(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, prefix: list[dict], response: dict, extra: dict, expected: bool
) -> None:
    monkeypatch.setattr(session_state, "state_path", lambda _, *, state_root=None: (state_root or tmp_path) / "state.json")
    path = tmp_path / "transcript.jsonl"
    mixed = _call("Read", "tool", {"file_path": "not visible"})
    mixed["message"]["content"][:0] = response["message"]["content"]
    entries = [_SEND_NOTICE, _HUMAN, *prefix, *_response("m1", mixed)]
    for include_contract in (False, True):
        path.write_text(
            "\n".join(json.dumps(entry) for entry in (entries if include_contract else entries[1:])),
            encoding="utf-8",
        )
        payload = {"transcript_path": str(path), "tool_use_id": "tool", **extra}
        assert bool(delivered_repost_gate.pretooluse_notice(payload, "delivery-progress")) is (expected and include_contract)


_STOP_CONTEXT = {"type": "attachment", "attachment": {"type": "hook_additional_context", "hookEvent": "Stop", "content": []}}
_TURN_END = {"type": "system", "subtype": "turn_duration"}
_EMPTY_WAKE = {"type": "user", "message": {"content": []}}


@pytest.mark.parametrize(
    ("between", "later", "expected"),
    [
        ([_STOP_CONTEXT], [], True),
        ([_TURN_END, _EMPTY_WAKE], [], True),
        ([_HUMAN], [], False),
        ([_TASK_NOTIFICATION], [], False),
        ([*_COMPACT], [], False),
        ([_TURN_END, _EMPTY_WAKE], [_call("Read", "earlier", {}), _result("earlier")], False),
    ],
    ids=["stop-hook-continuation", "wake-without-prompt", "human", "task-notification", "compaction", "not-first-call"],
)
def test_pretooluse_notifies_tool_call_after_text_only_response(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, between: list[dict], later: list[dict], expected: bool
) -> None:
    monkeypatch.setattr(session_state, "state_path", lambda _, *, state_root=None: (state_root or tmp_path) / "state.json")
    path = tmp_path / "transcript.jsonl"
    entries = [
        _SEND_NOTICE,
        _HUMAN,
        *_response("m1", _text("途中の報告です。")),
        *between,
        *_response("m2", *later[:1]),
        *later[1:],
        *_response("m3", _call("Read", "tool", {})),
    ]
    path.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")
    notice = delivered_repost_gate.pretooluse_notice({"transcript_path": str(path), "tool_use_id": "tool"}, "delivery-progress")
    assert bool(notice) is expected
    if expected:
        assert "通常本文だけの応答の後" in (notice or "")


@pytest.mark.parametrize("required", [False, True])
def test_pretooluse_result_is_stable_while_the_transcript_grows(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, required: bool
) -> None:
    monkeypatch.setattr(session_state, "state_path", lambda _, *, state_root=None: (state_root or tmp_path) / "state.json")
    path = tmp_path / "transcript.jsonl"
    prefix = ([_SEND_NOTICE] if required else []) + [_HUMAN, _text("過去" * 500), *_COMPACT]
    path.write_text("".join(json.dumps(entry) + "\n" for entry in prefix), encoding="utf-8")
    payload = {"transcript_path": str(path), "tool_use_id": "tool"}
    assert delivered_repost_gate.pretooluse_notice(payload, "delivery-progress") is None

    with path.open("a", encoding="utf-8") as stream:
        for entry in _response("m1", _text("途中の応答"), _call("Read", "tool", {})):
            stream.write(json.dumps(entry) + "\n")
    assert bool(delivered_repost_gate.pretooluse_notice(payload, "delivery-progress")) is required
    assert bool(delivered_repost_gate.pretooluse_notice(payload, "delivery-progress")) is required


def test_pretooluse_falls_back_when_new_delivery_contract_has_no_line_ending(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_state, "state_path", lambda _, *, state_root=None: (state_root or tmp_path) / "state.json")
    path = tmp_path / "transcript.jsonl"
    prefix = [_HUMAN, *_response("m1", _text("途中の応答" * 50), _call("Read", "tool", {}))]
    path.write_text("".join(json.dumps(entry) + "\n" for entry in prefix), encoding="utf-8")
    payload = {"transcript_path": str(path), "tool_use_id": "tool"}
    assert delivered_repost_gate.pretooluse_notice(payload, "delivery-progress") is None
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(_SEND_NOTICE))

    assert delivered_repost_gate.pretooluse_notice(payload, "delivery-progress")


_SCOPE_BODY = "発話の理解: 既存の項目だけを編集します。"
_RETRY_SCOPE = _call(_SEND_TO_USER, "s2", {"message": _SCOPE_BODY})
_SCOPE_RECEIPT = _result("s2", content='{"ok":true}')


@pytest.mark.parametrize(
    ("tool", "later", "expected"),
    [
        ("Edit", [], True),
        ("Read", [], False),
        ("Edit", [_HUMAN], False),
        ("Edit", [_RETRY_SCOPE, _result("s2")], True),
        ("Edit", [_RETRY_SCOPE, _SCOPE_RECEIPT], False),
        ("Edit", [_call(_SEND_TO_USER, "s2", {"message": "発話の理解: 対象を確定しました。"}), _SCOPE_RECEIPT], True),
        ("Edit", [_SEND, _result()], True),
    ],
)
@pytest.mark.parametrize("pending", [False, True])
def test_scope_delivery_failure_is_noticed_only_on_edit(tmp_path, monkeypatch, tool, later, expected, pending):
    monkeypatch.setattr(session_state, "state_path", lambda _, *, state_root=None: (state_root or tmp_path) / "state.json")
    if pending:
        uwi_watch.add("scope-delivery", ["20261204-173521-001.md"])
    path = tmp_path / "transcript.jsonl"
    scope = _call(_SEND_TO_USER, "scope", {"message": _SCOPE_BODY})
    path.write_text(
        "\n".join(
            json.dumps(entry, ensure_ascii=False)
            for entry in [_SEND_NOTICE, _HUMAN, scope, _result("scope", error=True), *later]
        )
        + "\n",
        encoding="utf-8",
    )
    payload = {"tool_name": tool, "transcript_path": str(path), "tool_use_id": "next"}
    notice = delivered_repost_gate.pretooluse_notice(payload, "scope-delivery")
    assert bool(notice and "送達結果を確認できていません" in notice) is expected
    assert bool(notice and "既存のUWIの回答状況" in notice) is (expected and pending)


@pytest.mark.parametrize("later_text", ["発話の理解: 確定した項目だけを編集します。", "進捗は順調です。"])
@pytest.mark.parametrize("edit_before_receipt", [False, True])
def test_scope_notice_is_not_repeated_after_a_different_receipt(tmp_path, monkeypatch, capsys, later_text, edit_before_receipt):
    monkeypatch.setattr(session_state, "state_path", lambda _, *, state_root=None: (state_root or tmp_path) / "state.json")
    path = tmp_path / "transcript.jsonl"
    scope = _call(_SEND_TO_USER, "scope", {"message": _SCOPE_BODY})
    entries = [_SEND_NOTICE, _HUMAN, scope, _result("scope", error=True)]

    def notice():
        path.write_text("\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries) + "\n", encoding="utf-8")
        payload = {
            "session_id": "scope-delivery",
            "tool_name": "Edit",
            "transcript_path": str(path),
            "tool_use_id": "next",
        }
        assert dispatch.main(json.dumps(payload)) == 0
        out = json.loads(capsys.readouterr().out or "{}").get("hookSpecificOutput", {})
        assert "permissionDecision" not in out
        return bool(out.get("additionalContext"))

    if edit_before_receipt:
        assert notice()
        uwi_watch.add("scope-delivery", ["20261204-173521-001.md"])
    entries += [_call(_SEND_TO_USER, "s2", {"message": later_text}), _SCOPE_RECEIPT]
    assert notice() is not edit_before_receipt
    assert not notice()

    entries += [_HUMAN, _call(_SEND_TO_USER, "new-scope", {"message": _SCOPE_BODY}), _result("new-scope", error=True)]
    assert notice()


def test_scope_notice_shows_the_repeat_count_and_the_treatment_after_a_confirmed_receipt(tmp_path, monkeypatch, capsys):
    """範囲の送達を確かめないままの編集を繰り返すと2回目に回数を示し、確かめた後の編集を処置として扱う。

    pyfltr: allow-comment
    """
    monkeypatch.setattr(session_state, "state_path", lambda _, *, state_root=None: (state_root or tmp_path) / "state.json")
    path = tmp_path / "transcript.jsonl"
    entries = [_SEND_NOTICE, _HUMAN, _call(_SEND_TO_USER, "scope", {"message": _SCOPE_BODY}), _result("scope", error=True)]

    def context() -> str:
        path.write_text("\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries) + "\n", encoding="utf-8")
        payload = {"session_id": "scope-repeat", "tool_name": "Edit", "transcript_path": str(path), "tool_use_id": "next"}
        assert dispatch.main(json.dumps(payload)) == 0
        return json.loads(capsys.readouterr().out or "{}").get("hookSpecificOutput", {}).get("additionalContext", "")

    first = context()
    assert "送達結果を確認できていません" in first and "回目" not in first
    entries += [_HUMAN, _call(_SEND_TO_USER, "scope-2", {"message": _SCOPE_BODY + "（2）"}), _result("scope-2", error=True)]
    assert "この原因の警告は2回目" in context()
    entries += [
        _call(_SEND_TO_USER, "scope-ok", {"message": _SCOPE_BODY + "（2）"}),
        _result("scope-ok", content='{"ok":true}'),
    ]
    assert "送達結果を確認できていません" not in context()
    counts = session_state.read_state("scope-repeat")["warn_notice_counts"]
    assert [values[-1] for key, values in counts.items() if key.endswith("|unconfirmed-scope-before-edit")] == ["treated"]
    entries += [_HUMAN, _call(_SEND_TO_USER, "scope-3", {"message": _SCOPE_BODY + "（3）"}), _result("scope-3", error=True)]
    third = context()
    assert "送達結果を確認できていません" in third and "処置したが" in third
