"""送達後の終了応答と、未送達の本文への切替をStop入力で確かめる。"""

# pylint: disable=protected-access

import json
import pathlib

import pytest

from agent_toolkit._common import session_state
from agent_toolkit._hooks import delivered_repost_gate, progress_self_check, stop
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


def _stop(entries: list[dict], tmp_path: pathlib.Path, **extra: object) -> dict:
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
def test_pretooluse_reads_only_recent_records(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, required: bool) -> None:
    monkeypatch.setattr(session_state, "state_path", lambda _, *, state_root=None: (state_root or tmp_path) / "state.json")
    path = tmp_path / "transcript.jsonl"
    prefix = ([_SEND_NOTICE] if required else []) + [_HUMAN, _text("過去" * 500), *_COMPACT]
    path.write_text("".join(json.dumps(entry) + "\n" for entry in prefix), encoding="utf-8")
    payload = {"transcript_path": str(path), "tool_use_id": "tool"}
    assert delivered_repost_gate.pretooluse_notice(payload, "delivery-progress") is None

    with path.open("a", encoding="utf-8") as stream:
        for entry in _response("m1", _text("途中の応答"), _call("Read", "tool", {})):
            stream.write(json.dumps(entry) + "\n")

    offsets: list[int] = []
    read = delivered_repost_gate.transcript.read_transcript_bytes

    def record_offset(path: str, *, offset: int = 0) -> bytes | None:
        offsets.append(offset)
        return read(path, offset=offset)

    monkeypatch.setattr(delivered_repost_gate.transcript, "read_transcript_bytes", record_offset)
    assert bool(delivered_repost_gate.pretooluse_notice(payload, "delivery-progress")) is required
    assert bool(delivered_repost_gate.pretooluse_notice(payload, "delivery-progress")) is required
    assert len(offsets) == 2 and all(offset > 1000 for offset in offsets)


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

    offsets: list[int] = []
    read = delivered_repost_gate.transcript.read_transcript_bytes

    def record_offset(path: str, *, offset: int = 0) -> bytes | None:
        offsets.append(offset)
        return read(path, offset=offset)

    monkeypatch.setattr(delivered_repost_gate.transcript, "read_transcript_bytes", record_offset)
    assert delivered_repost_gate.pretooluse_notice(payload, "delivery-progress")
    assert len(offsets) == 2 and offsets[0] > 0 and offsets[1] == 0


@pytest.mark.parametrize(("first_event", "next_event"), [("Stop", "send"), ("Stop", "progress"), ("PreToolUse", "send")])
def test_progress_report_reminds_once_without_blocking_or_editing(tmp_path, monkeypatch, capsys, first_event, next_event):
    monkeypatch.setattr(delivered_repost_gate.process_loop_session, "is_identified_process_loop_session", lambda *_args: True)
    path = tmp_path / "throughput.jsonl"
    payload = {"transcript_path": str(path), "session_id": "root"}
    counts = "adopted 1件、統合済み（観測待ち）2件、新規3件、処理可能の残り9件"
    load = "検証枠の待ち2件、CPUの1分load 6"
    action = f"{counts}。{load}。検証枠の飽和。\n打ち手: 検証の再利用・影響範囲への縮小：dotfilesの横断検証；再実行→再利用"

    def notice(at):
        return {
            "type": "attachment",
            "attachment": {
                "type": "hook_additional_context",
                "hookEvent": "PostToolUse",
                "content": [
                    '<atk-auto source="progress-self-check" kind="notice">\n'
                    f"WI処理量: {counts}。\n律速の観測: {load}。\n点検時刻: {at}。\n要打ち手: 検証枠の飽和。\n</atk-auto>"
                ],
            },
        }

    def write(*entries):
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in entries), encoding="utf-8")

    def stop_context(body):
        result = stop.evaluate(json.dumps({**payload, "last_assistant_message": body}))
        assert result.get("decision") != "block"
        assert result.get("continue") is not False
        output = result.get("hookSpecificOutput")
        return output.get("additionalContext", "") if isinstance(output, dict) else ""

    def send_context(body):
        call = {**payload, "cwd": str(tmp_path), "tool_name": _SEND_TO_USER, "tool_input": {"message": body}}
        assert dispatch.main(json.dumps(call)) == 0
        stdout = capsys.readouterr().out
        result = json.loads(stdout).get("hookSpecificOutput", {}) if stdout else {}
        assert result.get("permissionDecision") != "deny"
        assert result.get("updatedInput") is None
        return result.get("additionalContext", "")

    events = {"Stop": stop_context, "PreToolUse": send_context}
    first = events.pop(first_event)
    second = next(iter(events.values()))
    write(_HUMAN, notice(1800))
    assert "atk-throughput-report" not in first(action)
    reminder = first("作業を続けます。")
    if first_event == "Stop":
        assert "atk-throughput-report" not in reminder
        if next_event == "progress":
            monkeypatch.setattr(progress_self_check, "_render_notice", lambda *_: "次の進捗点検です。")
            assert progress_self_check.claim_notice(payload, now=1800.0) is None
            reminder = progress_self_check.claim_notice(payload, now=3600.0)
        else:
            reminder = send_context("次の報告です。")
    assert reminder is not None
    assert 'source="atk-throughput-report" kind="notice"' in reminder
    assert "次の報告" in reminder and counts in reminder and load in reminder and "打ち手" in reminder
    assert "補足だけの送信はしない" in reminder
    assert "atk-throughput-report" not in send_context("続報です。")
    assert "atk-throughput-report" not in second("続報です。")
    assert "atk-throughput-report" not in first("同じ点検についての続報です。")

    sent = _call(_SEND_TO_USER, "s1", {"message": action})
    receipt = _result(content='{"ok":true}')
    write(_HUMAN, notice(1800), sent, receipt, notice(3600), sent, _result(error=True))
    assert "atk-throughput-report" not in stop_context(action)
    assert "別の打ち手" in send_context(action)
    write(_HUMAN, notice(1800), notice(3600), notice(5400), sent, receipt)
    assert "atk-throughput-report" not in first("送達済みの点検後の続報です。")
    if first_event == "Stop" and next_event == "send":
        for stamp in (7200, 9000):
            write(_HUMAN, notice(stamp))
            assert "atk-throughput-report" not in stop_context("作業を続けます。")
            assert send_context("次の報告です。").count('source="atk-throughput-report"') == 1
            assert "atk-throughput-report" not in send_context("同じ点検の続報です。")


def test_progress_reuses_previous_hourly_goal_and_requires_pressure_values():
    counts = "adopted 1件、統合済み（観測待ち）2件、新規0件、処理可能の残り9件"
    bottlenecks = "検証枠の待ち2件（2枠、最大15分）、CPUの1分load 6（4コア）、交代0件、実行レビュー2回目以降の不合格1件"
    previous = "打ち手: レーン数の増減：dotfiles；２本→３本"
    same = "打ち手: レーン数の増減： DOTFILES ； 2本 → 3本。"
    changed = "打ち手: レーン数の増減：dotfiles；3本→2本"
    checks: list[dict] = [
        {"conditions": {"停滞"}, "target": True, "actions": delivered_repost_gate._progress_actions(previous)},
        {"conditions": set(), "target": None, "actions": set()},
        {"conditions": {"停滞"}, "target": True, "figures": counts, "bottlenecks": bottlenecks},
    ]
    assert "律速" in (delivered_repost_gate._missing_progress(checks, counts) or "")
    report = f"{counts}。{bottlenecks}。停滞。\n"
    assert "別の打ち手" in (delivered_repost_gate._missing_progress(checks, report + same) or "")
    assert "打ち手" in (delivered_repost_gate._missing_progress(checks, report + "打ち手: レーン数の増減：未定") or "")
    assert delivered_repost_gate._missing_progress(checks, report + changed) is None


def test_throughput_report_limits_pressure_excerpt_without_changing_the_check():
    figures = "作業項目を2件処理した"
    bottlenecks = "検証枠の待機" + "詳細" * 500
    checks = [{"conditions": set(), "figures": figures, "bottlenecks": bottlenecks}]

    reminder = delivered_repost_gate._missing_progress(checks, figures) or ""
    assert "検証枠の待機" in reminder
    assert "残りは省略" in reminder
    assert len(reminder) < 700
    assert delivered_repost_gate._missing_progress(checks, f"{figures}。{bottlenecks}") is None


def test_throughput_gate_reads_compact_progress_self_check_notice(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    from agent_toolkit._agents_server import progress_evidence  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.config import ConfiguredRepository  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, RepositorySnapshot  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.readiness import ReadinessResult  # pylint: disable=import-outside-toplevel
    from agent_toolkit._hooks import progress_self_check  # pylint: disable=import-outside-toplevel

    repo = ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    assigned = progress_evidence.Assignments(complete=True)
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args: assigned)
    scope = RepositorySnapshot(
        repo,
        ((pathlib.Path("20261201-010000-001.md"), repo.key, "", "inbox", "awi"),),
        ReadinessResult(ready=("20261201-010000-001.md",)),
        tmp_path,
    )
    body = progress_self_check._point_text("compact-gate", ProgressWiSnapshot((), (scope,), (repo,)), 3600.0, {})
    wrapped = f'<atk-auto source="progress-self-check" kind="notice">\n{body}\n</atk-auto>'
    path = tmp_path / "transcript.jsonl"
    entry = {
        "type": "attachment",
        "attachment": {"type": "hook_additional_context", "hookEvent": "PostToolUse", "content": [wrapped]},
    }
    path.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    records = delivered_repost_gate.throughput_records(str(path))
    assert len(records) == 1
    assert records[0]["time"] == 3600
    assert "adopted " in records[0]["figures"]
    assert "CPUの1分load" in records[0]["bottlenecks"]
