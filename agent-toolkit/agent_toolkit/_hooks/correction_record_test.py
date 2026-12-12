import json
import pathlib

import pytest

from agent_toolkit._atk.managed_temp.creation import session_temp_path
from agent_toolkit._testing.pretooluse_support import _run

_UTTERANCE = "src/example.py の戻り値が違います。条件を確かめて直してください。"
_CLASSIFICATION = "分類: 是正・要望"
_NOTICE = "この是正の処置前の記録がありません"
_START = "mcp__plugin_agent-toolkit_agents_server__start"
_SEND = "mcp__plugin_agent-toolkit_agents_server__send_message"
_REPORT = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
_SESSION = "661afa20-8582-4387-91e0-171d1306efdb"
_RECORD = f"""## 返り値の是正
出所: {_UTTERANCE}
- 期待: 入力の型を保つ。
- 原因: 対応不十分・考慮漏れ。既定値が変わった。
- 構造: 旧契約を試験していなかった。
- 対策: 直す。既定値を戻す。
- 回帰防止: 既定値の試験を追加する予定。
- 類似見直し: 利用側を確認する予定。
- 再発防止: 試験。異なる既定値を検出する。
- 確認: 修正後に試験を行う予定。
"""


def _assistant(*blocks: dict) -> dict:
    return {"type": "assistant", "message": {"content": list(blocks)}}


def _call(name: str, args: dict, identifier: str) -> dict:
    return _assistant({"type": "tool_use", "name": name, "id": identifier, "input": args})


def _result(identifier: str, *, failed: bool) -> dict:
    return {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": identifier, "is_error": failed}]},
    }


class HookCase:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory
        self.path = directory / "transcript.jsonl"
        self.note = directory / "notes.md"
        self.env = {"XDG_STATE_HOME": str(directory / "state"), "XDG_CACHE_HOME": str(directory / "cache")}

    def turn(self, *, identifier: str = "h1", queued: bool = False, classification: str = _CLASSIFICATION) -> None:
        origin = {"kind": "human"}
        body = (
            {"type": "attachment", "attachment": {"type": "queued_command", "prompt": _UTTERANCE, "origin": origin}}
            if queued
            else {"type": "user", "origin": origin, "message": {"content": _UTTERANCE}}
        )
        self.append({**body, "uuid": identifier}, _assistant({"type": "text", "text": classification}))

    def append(self, *entries: dict) -> None:
        with self.path.open("a", encoding="utf-8") as stream:
            for entry in entries:
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def record(self, *, text: str = _RECORD, result: bool | None = True) -> None:
        self.append(_call("Write", {"file_path": str(self.note), "content": text}, "write-record"))
        if result is True:
            self.note.write_text(text, encoding="utf-8")
        if result is not None:
            self.append(_result("write-record", failed=not result))

    def pre(
        self,
        expected: bool,
        name: str = _START,
        args: dict | None = None,
        **extra: object,
    ) -> None:
        response = _run(
            {
                "session_id": _SESSION,
                "transcript_path": str(self.path),
                "cwd": str(self.directory),
                "tool_name": name,
                "tool_input": {"mode": "delegate", "prompt": f"是正「{_UTTERANCE}」を実施してください。"}
                if args is None
                else args,
                **extra,
            },
            self.env,
        )
        assert response.returncode == 0 and not response.stderr
        output = json.loads(response.stdout) if response.stdout else {}
        hook_output = output.get("hookSpecificOutput", {})
        assert hook_output.get("permissionDecision") != "deny"
        assert hook_output.get("additionalContext", "").count(_NOTICE) == int(expected)


@pytest.mark.parametrize("before", ["none", "skill", "failed", "unrelated", "referenced", "quoted"])
def test_warns_once_before_first_related_delegation(tmp_path: pathlib.Path, before: str) -> None:
    case = HookCase(tmp_path)
    case.turn()
    if before == "skill":
        case.append(_call("Skill", {"skill": "agent-basics:bugfix"}, "skill"), _result("skill", failed=False))
    elif before == "failed":
        case.record(result=False)
    elif before == "unrelated":
        case.record(text=_RECORD.replace(_UTTERANCE, "前回の別件"))
    elif before == "referenced":
        case.record(text=f"## 未処理の是正\n出所: {_UTTERANCE}\n作業記録は後で残す。\n" + _RECORD.replace(_UTTERANCE, "別件"))
    elif before == "quoted":
        case.record(text=f"~~~md\n{_RECORD}~~~\n")
    case.pre(True)
    case.record()
    case.pre(False)
    case.turn(identifier="h2", queued=True)
    case.pre(True)
    case.pre(False)


@pytest.mark.parametrize("result", [True, None])
def test_saved_and_unobservable_record_do_not_warn(tmp_path: pathlib.Path, result: bool | None) -> None:
    case = HookCase(tmp_path)
    case.turn()
    case.record(result=result)
    case.pre(False)


@pytest.mark.parametrize(
    "classification",
    ["分類: 要望", "分類: 是正・依頼", "分類: 是正,要望", "> 分類: 是正", "~~~text\n分類: 是正\n~~~", "返信は是正と書く"],
)
def test_only_unquoted_classification_counts(tmp_path: pathlib.Path, classification: str) -> None:
    case = HookCase(tmp_path)
    case.turn(classification=classification)
    case.pre(False)


def test_only_related_observable_actions_count(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn()
    case.pre(False, "Read", {"file_path": "src/example.py"})
    case.pre(False, "Bash", {"command": "git log -- src/example.py"})
    case.pre(False, "Bash", {"command": "sh ./wrapper.sh"})
    case.pre(False, _SEND, {"message": "別件の案内をお願いします。"})
    case.pre(False, "Write", {"file_path": "src/example.py", "content": _RECORD})
    case.pre(False, agent_id="another-agent")
    case.pre(False, turn_id="codex-turn")
    case.pre(True, _SEND, {"message": f"是正「{_UTTERANCE}」の修正をお願いします。"})


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("Edit", {"file_path": "src/example.py", "old_string": "return 1", "new_string": "return None"}),
        ("Bash", {"command": "git restore -- src/example.py"}),
    ],
)
def test_identifiable_edit_and_git_mutation(tmp_path: pathlib.Path, name: str, args: dict) -> None:
    case = HookCase(tmp_path)
    case.turn()
    case.pre(True, name, args)


def test_bash_start_reads_existing_arguments_file(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = HookCase(tmp_path)
    monkeypatch.setenv("XDG_CACHE_HOME", case.env["XDG_CACHE_HOME"])
    directory = session_temp_path(_SESSION)
    directory.mkdir(parents=True)
    options = directory / "start.json"
    options.write_text(json.dumps({"mode": "delegate", "prompt": _UTTERANCE}), encoding="utf-8")
    case.turn()
    case.pre(True, "Bash", {"command": f"atk agents start --arguments-file '{options}'"})


@pytest.mark.parametrize("failed", [True, False])
def test_mcp_classification_receipt_and_shell_record(tmp_path: pathlib.Path, failed: bool) -> None:
    case = HookCase(tmp_path)
    case.turn(classification="")
    report = _result("classification", failed=False)
    report["message"]["content"][0]["content"] = [{"type": "text", "text": '{"ok":true}'}]
    command = f"cat >> '{case.note}' <<'NOTE'\n{_RECORD}NOTE"
    if not failed:
        case.note.write_text(_RECORD, encoding="utf-8")
    case.append(
        _call(_REPORT, {"message": f"発話の理解: 返り値の指摘\n{_CLASSIFICATION}"}, "classification"),
        report,
        _call("Bash", {"command": command}, "save-note"),
        _result("save-note", failed=failed),
    )
    case.pre(failed)


def test_new_noncorrection_classification_does_not_inherit_previous_turn(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn()
    case.turn(identifier="new", queued=True, classification="分類: 要望")
    case.pre(False)


def test_unavailable_transcript_result_is_not_an_absence(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn()
    with case.path.open("a", encoding="utf-8") as stream:
        stream.write('{"type":"user"')
    case.pre(False)


def test_bash_indirect_write_is_not_assumed_successful_or_missing(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn()
    case.append(
        _call("Bash", {"command": f"make-record <<'NOTE'\n{_RECORD}NOTE"}, "save-note"),
        _result("save-note", failed=False),
    )
    case.pre(False)


def test_async_start_uses_nested_arguments_for_the_same_utterance(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn()
    args = {"request_id": "request", "arguments": {"mode": "delegate", "prompt": f"是正「{_UTTERANCE}」を処置する。"}}
    name = "mcp__plugin_agent-toolkit_agents_server__start_submit"
    case.pre(False, name, {"request_id": "another", "arguments": {"prompt": "別件の作業を実施する。"}})
    case.pre(True, name, args)
    case.pre(False, name, args)


def test_saved_note_with_physical_source_reference(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn()
    case.record(text=_RECORD.replace(_UTTERANCE, f"`claude:{_SESSION}:1`"))
    case.pre(False)


def test_reference_to_an_older_utterance_does_not_exempt_the_current_one(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn(identifier="earlier")
    case.turn()
    case.record(text=_RECORD.replace(_UTTERANCE, f"`claude:{_SESSION}:1`"))
    case.pre(True)


def test_successful_edits_complete_the_same_earlier_record(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn()
    confirm = next(line for line in _RECORD.splitlines() if line.startswith("- 確認:"))
    case.record(text=_RECORD.replace(confirm, "記入前"))
    case.note.write_text(_RECORD, encoding="utf-8")
    args = {"file_path": str(case.note), "old_string": "記入前", "new_string": confirm}
    case.append(_call("Edit", args, "finish"), _result("finish", failed=False))
    case.pre(False)


def test_a_successful_write_no_longer_counts_after_overwrite(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn()
    case.record()
    case.note.write_text("# 記録\n", encoding="utf-8")
    case.append(
        _call("Write", {"file_path": str(case.note), "content": "# 記録\n"}, "replace-record"),
        _result("replace-record", failed=False),
    )
    case.pre(True)


def test_existing_note_does_not_count_as_a_successful_write_for_the_current_actor(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn()
    case.note.write_text(_RECORD, encoding="utf-8")
    args = {"file_path": str(case.note), "content": _RECORD}
    case.append(_call("Write", args, "other") | {"isSidechain": True}, _result("other", failed=False))
    case.pre(True)


@pytest.mark.parametrize("source_line,expected", [(1, True), (3, False)])
def test_identical_utterance_respects_the_explicit_source_in_a_current_write(
    tmp_path: pathlib.Path, source_line: int, expected: bool
) -> None:
    case = HookCase(tmp_path)
    case.turn(identifier="previous")
    case.turn(identifier="current")
    text = _RECORD.replace(
        f"出所: {_UTTERANCE}",
        f"出所: `claude:{_SESSION}:{source_line}`\nユーザー発話（逐語）:「{_UTTERANCE}」",
    )
    case.record(text=text)
    case.pre(expected)
    case.pre(False)


def test_explicit_old_uuid_is_not_overridden_by_the_repeated_quote(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    previous = "356d4518-778d-460e-906c-1c7ea52495b9"
    case.turn(identifier=previous)
    case.turn()
    case.record(text=_RECORD.replace(f"出所: {_UTTERANCE}", f"出所: {previous}\n逐語: {_UTTERANCE}"))
    case.pre(True)


@pytest.mark.parametrize("subject", ["quote", "old-source", "current-source", "no-subject"])
@pytest.mark.parametrize("cause_has_reference", [False, True])
def test_record_subject_is_independent_of_cause_evidence(
    tmp_path: pathlib.Path, subject: str, cause_has_reference: bool
) -> None:
    case = HookCase(tmp_path)
    case.turn(identifier="previous")
    case.turn(identifier="current")
    quote = f"ユーザー発話（逐語）:「{_UTTERANCE}」"
    subject_line = {
        "quote": quote,
        "old-source": f"出所: `claude:{_SESSION}:1`\n{quote}",
        "current-source": f"出所: `claude:{_SESSION}:3`\n{quote}",
        "no-subject": "",
    }[subject]
    text = _RECORD.replace(f"出所: {_UTTERANCE}", subject_line)
    if cause_has_reference:
        text = text.replace(
            "既定値が変わった。",
            f"既定値が変わった。過去の判定は `claude:{_SESSION}:1` で、今回の観測は `claude:{_SESSION}:3`。",
        )
    if subject == "no-subject":
        text = text.replace("既定値が変わった。", f"既定値が変わった。利用側の記録に {quote} がある。")
    case.record(text=text)
    case.pre(subject in {"old-source", "no-subject"})


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
def test_json_lines_uses_physical_line_boundaries(tmp_path: pathlib.Path, separator: str) -> None:
    case = HookCase(tmp_path)
    case.turn()
    case.append(_assistant({"type": "text", "text": f"発話中の区切り{separator}文字"}))
    case.pre(True)


def test_queued_correction_before_large_line(tmp_path: pathlib.Path) -> None:
    case = HookCase(tmp_path)
    case.turn(queued=True)
    case.append({"type": "api-request-blob", "data": "a" * (2**20 + 1)})
    case.pre(True)
