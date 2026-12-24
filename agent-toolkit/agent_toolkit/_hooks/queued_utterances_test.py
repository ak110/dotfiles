"""ターンの途中に届いた人の発話（`queued_command`）への通知を、UserPromptSubmitとPostToolUseの入口で確かめる。

pyfltr: allow-comment

通知は発行元（`source`）の属性と発話の冒頭で数え、案内の文面は期待値に使わない。
"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._hooks import work_contract
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_SESSION = "3c1f7a52-9d8e-4b6a-a0f1-6e2d4c8b9a17"
_HEAD = "ターンの途中にユーザー発話が届いた"
_MISSING_CONFIRMATION = "進める前にいったん方針が合ってるか確認しなさいよ。見当違いの方向に勝手に進めないで。"


def _queued(text: str, identifier: str, **overrides: object) -> dict:
    """2026年12月13日の会話の856行目と同じ形の記録。  pyfltr: allow-comment"""
    attachment: dict[str, object] = {
        "type": "queued_command",
        "prompt": text,
        "source_uuid": f"source-{identifier}",
        "commandMode": "prompt",
        "origin": {"kind": "human"},
        "humanTurn": True,
    }
    entry: dict[str, object] = {
        "type": "attachment",
        "isSidechain": False,
        "attachment": attachment,
        "uuid": f"entry-{identifier}",
    }
    for key, value in overrides.items():
        (attachment if key in attachment else entry)[key] = value
    return entry


class Case:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory
        self.path = directory / "transcript.jsonl"
        self.path.touch()
        self.calls = 0

    def base(self, **extra: object) -> dict:
        return {"session_id": _SESSION, "transcript_path": str(self.path), "cwd": str(self.directory), **extra}

    def append(self, *entries: dict) -> None:
        with self.path.open("a", encoding="utf-8") as stream:
            for entry in entries:
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def prompt(self, text: str) -> str:
        self.append({"type": "user", "origin": {"kind": "human"}, "message": {"content": text}})
        response = _run_hook_in_process("user_prompt_submit", {**self.base(), "prompt": text}, {})
        assert response.returncode == 0
        return self._context(response.stdout)

    def tool(self, **extra: object) -> str:
        self.calls += 1
        payload = {
            **self.base(**extra),
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "true"},
            "tool_response": {"stdout": "", "stderr": ""},
            "tool_use_id": f"toolu_{self.calls}",
        }
        response = _run_hook_in_process("posttooluse", payload, {})
        assert response.returncode == 0
        return self._context(response.stdout)

    @staticmethod
    def _context(stdout: str) -> str:
        return json.loads(stdout).get("hookSpecificOutput", {}).get("additionalContext", "") if stdout.strip() else ""


def _mid_turn(context: str) -> int:
    return context.count(_HEAD)


def test_each_queued_utterance_gets_one_notice_after_the_next_tool_call(tmp_path: pathlib.Path) -> None:
    case = Case(tmp_path)
    case.prompt("記事を検討して")
    assert _mid_turn(case.tool()) == 0
    case.append(_queued(_MISSING_CONFIRMATION, "a"))
    context = case.tool()
    assert _mid_turn(context) == 1
    assert "進める前にいったん方針が合ってるか" in context
    assert _mid_turn(case.tool()) == 0
    case.append(_queued("1つ目の補足", "b"), _queued("2つ目の補足", "c"))
    context = case.tool()
    assert _mid_turn(context) == 2
    assert "1つ目の補足" in context and "2つ目の補足" in context
    assert _mid_turn(case.tool()) == 0


def test_same_text_sent_again_is_a_new_utterance(tmp_path: pathlib.Path) -> None:
    case = Case(tmp_path)
    case.prompt("始めて")
    case.append(_queued("待って", "a"))
    assert _mid_turn(case.tool()) == 1
    case.append(_queued("待って", "b"))
    assert _mid_turn(case.tool()) == 1


def test_utterance_kept_across_compaction_is_reported_once(tmp_path: pathlib.Path) -> None:
    case = Case(tmp_path)
    case.prompt("始めて")
    case.append(_queued("待って", "a"))
    assert _mid_turn(case.tool()) == 1
    case.append(
        {"type": "system", "subtype": "compact_boundary"},
        {**_queued("待って", "copy", source_uuid=None), "copyOf": "entry-a"},
    )
    assert _mid_turn(case.tool()) == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"origin": {"kind": "task-notification"}},
        {"origin": None},
        {"isSidechain": True},
        {"prompt": "<task-notification>\n<task-id>x</task-id>\n</task-notification>"},
    ],
    ids=["notification", "no-origin", "sidechain", "harness"],
)
def test_non_human_queued_inputs_get_no_notice(tmp_path: pathlib.Path, overrides: dict) -> None:
    case = Case(tmp_path)
    case.prompt("始めて")
    case.append(_queued("配送された本文", "a", **overrides))
    assert _mid_turn(case.tool()) == 0


def test_queued_utterances_before_the_turn_start_are_not_reported(tmp_path: pathlib.Path) -> None:
    case = Case(tmp_path)
    case.append(_queued("前のターンの発話", "old"))
    case.prompt("次の依頼")
    assert _mid_turn(case.tool()) == 0


def test_subagent_tool_calls_leave_the_utterance_to_the_main_agent(tmp_path: pathlib.Path) -> None:
    case = Case(tmp_path)
    case.prompt("始めて")
    case.append(_queued("止めて", "a"))
    assert _mid_turn(case.tool(agent_id="sub-1", agent_type="Explore")) == 0
    assert _mid_turn(case.tool()) == 1


def test_codex_payload_is_out_of_scope(tmp_path: pathlib.Path) -> None:
    case = Case(tmp_path)
    case.prompt("始めて")
    case.append(_queued("止めて", "a"))
    assert _mid_turn(case.tool(turn_id="turn-1")) == 0


def test_content_notices_follow_the_queued_utterance(tmp_path: pathlib.Path) -> None:
    case = Case(tmp_path)
    case.prompt("始めて")
    case.append(_queued("例えば20261213-111013-004.mdも確認して", "a"))
    context = case.tool()
    assert _mid_turn(context) == 1
    assert "atk wi show 20261213-111013-004.md" in context
    assert "原文の保持と取り込み" in context


def test_work_contract_notice_is_omitted_for_optional_memo(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = tmp_path / "work-contract.md"
    record.write_text("## 目的\n\n初版\n", encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda _session: record)
    case = Case(tmp_path)
    location = work_contract.short_notice(record)
    assert location not in case.prompt("始めて")
    case.append(_queued("補足1", "a"))
    context = case.tool()
    assert _mid_turn(context) == 1
    assert location not in context
    record.write_text("## 目的\n\n改訂版\n", encoding="utf-8")
    case.append(_queued("補足2", "b"))
    assert location not in case.tool()


def test_user_prompt_turn_start_notices_are_unchanged(tmp_path: pathlib.Path) -> None:
    case = Case(tmp_path)
    first = case.prompt("始めて")
    assert "「発話の理解」" in first
    assert _HEAD not in first
    assert "「発話の理解」" not in case.prompt("続けて")
