"""agent-toolkit/agent_toolkit/_common/transcript.py のテスト。"""

import json
import pathlib

import pytest

from agent_toolkit._common.transcript import (
    iter_latest_assistant_messages,
    iter_latest_assistant_text_messages,
    queued_prompt_text,
    read_transcript_lines,
)
from agent_toolkit._testing.helpers import _write_transcript


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        (" そのまま\n", " そのまま\n"),
        ("", ""),
        (None, None),
        ([{"type": "image", "text": "本文ではない"}, {"type": "text", "text": 1}], None),
        (
            [
                {"type": "text", "text": "画面の"},
                None,
                {"type": "image", "text": "本文ではない"},
                {"text": "本文ではない"},
                {"type": "text", "text": "説明"},
            ],
            "画面の説明",
        ),
    ],
)
def test_queued_prompt_text_preserves_only_typed_text(prompt: object, expected: str | None) -> None:
    assert queued_prompt_text(prompt) == expected


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_read_transcript_lines_preserves_json_strings(tmp_path: pathlib.Path, separator: str, ending: str) -> None:
    entries = [_user_entry(f"前{separator}後"), _assistant_entry([_text_block("回答")])]
    rows = [json.dumps(entries[0], ensure_ascii=False), "", "broken", json.dumps(entries[1], ensure_ascii=False)]
    path = tmp_path / "unicode.jsonl"
    path.write_bytes((ending.join(rows) + ending).encode("utf-8"))

    lines = read_transcript_lines(str(path))

    assert lines is not None
    assert lines == rows
    assert json.loads(lines[0]) == entries[0]
    assert list(iter_latest_assistant_messages(str(path))) == [entries[1]["message"]]


def test_read_transcript_lines_reads_record_joined_after_broken_utf8_fragment(tmp_path: pathlib.Path) -> None:
    """UTF-8の途中で途切れた断片に連結された直前の応答を、同じ位置で読み、他の行も読む。"""
    fragment = json.dumps(_assistant_entry([_text_block("途切れた応答")]), ensure_ascii=False).encode("utf-8")
    fragment = fragment[: fragment.index("途切れ".encode()) + 4]
    latest = _assistant_entry([_text_block("直前の応答")], msg_id="msg_latest")
    rows = [
        json.dumps(_user_entry("依頼"), ensure_ascii=False).encode("utf-8"),
        b'{"type":"user","message":{"role":"user","content":"' + b"\xff" + b'"}}',
        fragment + json.dumps(latest, ensure_ascii=False).encode("utf-8"),
    ]
    path = tmp_path / "joined.jsonl"
    path.write_bytes(b"\n".join(rows) + b"\n")

    lines = read_transcript_lines(str(path))

    assert lines is not None
    assert len(lines) == 3
    assert json.loads(lines[0]) == _user_entry("依頼")
    assert lines[1] == ""
    assert json.loads(lines[2]) == latest
    assert list(iter_latest_assistant_messages(str(path))) == [latest["message"]]


def _assistant_entry(content: list[dict], *, msg_id: str = "msg_a", stop_reason: str = "end_turn") -> dict:
    return {
        "type": "assistant",
        "message": {"id": msg_id, "role": "assistant", "content": content, "stop_reason": stop_reason},
    }


def _user_entry(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


def _text_block(text: str) -> dict:
    return {"type": "text", "text": text}


class TestIterLatestAssistantMessages:
    def test_extracts_single_assistant_turn(self, tmp_path: pathlib.Path):
        transcript = _write_transcript(
            tmp_path,
            [
                _user_entry("質問"),
                _assistant_entry([_text_block("回答")], msg_id="m1"),
            ],
        )
        messages = list(iter_latest_assistant_messages(str(transcript)))
        assert len(messages) == 1
        assert messages[0]["id"] == "m1"

    def test_merges_same_message_id(self, tmp_path: pathlib.Path):
        transcript = _write_transcript(
            tmp_path,
            [
                _user_entry("質問"),
                _assistant_entry([_text_block("part1")], msg_id="m1"),
                _assistant_entry([_text_block("part2")], msg_id="m1"),
            ],
        )
        messages = list(iter_latest_assistant_messages(str(transcript)))
        assert len(messages) == 2
        assert all(m["id"] == "m1" for m in messages)

    def test_excludes_sidechain(self, tmp_path: pathlib.Path):
        sidechain_entry = {
            "type": "assistant",
            "isSidechain": True,
            "message": {"id": "side", "role": "assistant", "content": [_text_block("sub")], "stop_reason": "end_turn"},
        }
        transcript = _write_transcript(
            tmp_path,
            [
                _user_entry("質問"),
                _assistant_entry([_text_block("回答")], msg_id="m1"),
                sidechain_entry,
            ],
        )
        messages = list(iter_latest_assistant_messages(str(transcript)))
        assert len(messages) == 1
        assert messages[0]["id"] == "m1"

    def test_breaks_on_non_assistant_after_assistant(self, tmp_path: pathlib.Path):
        transcript = _write_transcript(
            tmp_path,
            [
                _assistant_entry([_text_block("前ターン")], msg_id="m0"),
                _user_entry("中断"),
                _assistant_entry([_text_block("今ターン")], msg_id="m1"),
            ],
        )
        messages = list(iter_latest_assistant_messages(str(transcript)))
        assert len(messages) == 1
        assert messages[0]["id"] == "m1"

    def test_caps_at_three_entries(self, tmp_path: pathlib.Path):
        transcript = _write_transcript(
            tmp_path,
            [
                _user_entry("質問"),
                _assistant_entry([_text_block("a")], msg_id="m1"),
                _assistant_entry([_text_block("b")], msg_id="m1"),
                _assistant_entry([_text_block("c")], msg_id="m1"),
                _assistant_entry([_text_block("d")], msg_id="m1"),
            ],
        )
        messages = list(iter_latest_assistant_messages(str(transcript)))
        assert len(messages) == 3

    def test_empty_transcript_path(self, tmp_path: pathlib.Path):
        del tmp_path
        messages = list(iter_latest_assistant_messages(""))
        assert not messages

    def test_nonexistent_path(self, tmp_path: pathlib.Path):
        path = tmp_path / "missing.jsonl"
        messages = list(iter_latest_assistant_messages(str(path)))
        assert not messages

    def test_skips_invalid_json_lines(self, tmp_path: pathlib.Path):
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    "broken json line",
                    json.dumps(_assistant_entry([_text_block("回答")], msg_id="m1"), ensure_ascii=False),
                ],
            )
            + "\n",
            encoding="utf-8",
        )
        messages = list(iter_latest_assistant_messages(str(transcript)))
        assert len(messages) == 1
        assert messages[0]["id"] == "m1"

    def test_api_error_ends_search_without_returning_earlier_assistant(self, tmp_path: pathlib.Path):
        transcript = _write_transcript(
            tmp_path,
            [
                _assistant_entry([_text_block("以前の回答")], msg_id="m0"),
                _user_entry("次の質問"),
                _api_error_entry("The API request failed."),
                _system_entry(),
            ],
        )

        assert not list(iter_latest_assistant_messages(str(transcript)))


def _system_entry(subtype: str = "turn_duration") -> dict:
    return {"type": "system", "subtype": subtype}


def _api_error_entry(text: str) -> dict:
    return {
        "type": "assistant",
        "isApiErrorMessage": True,
        "message": {"id": "err", "role": "assistant", "content": [_text_block(text)], "stop_reason": None},
    }


class TestIterLatestAssistantTextMessages:
    """テキストを持つ直近ターンの抽出契約を検証する。"""

    def test_skips_turns_without_text(self, tmp_path: pathlib.Path) -> None:
        transcript = _write_transcript(
            tmp_path,
            [
                _assistant_entry([_text_block("回答")], msg_id="text"),
                _assistant_entry([{"type": "thinking", "thinking": "検討"}], msg_id="thinking"),
                _assistant_entry([{"type": "tool_use", "name": "Bash"}], msg_id="tool"),
            ],
        )

        messages = list(iter_latest_assistant_text_messages(str(transcript)))

        assert [message["id"] for message in messages] == ["text"]

    def test_merges_same_message_id_and_excludes_sidechain(self, tmp_path: pathlib.Path) -> None:
        sidechain = _assistant_entry([_text_block("子")], msg_id="side")
        sidechain["isSidechain"] = True
        transcript = _write_transcript(
            tmp_path,
            [
                _assistant_entry([_text_block("前半")], msg_id="text"),
                _assistant_entry([_text_block("後半")], msg_id="text"),
                sidechain,
            ],
        )

        messages = list(iter_latest_assistant_text_messages(str(transcript)))

        assert [message["id"] for message in messages] == ["text", "text"]

    def test_stops_at_api_error_and_handles_missing_input(self, tmp_path: pathlib.Path) -> None:
        transcript = _write_transcript(
            tmp_path,
            [_assistant_entry([_text_block("回答")]), _api_error_entry("API error")],
        )

        assert not list(iter_latest_assistant_text_messages(str(transcript)))
        assert not list(iter_latest_assistant_text_messages(str(tmp_path / "missing.jsonl")))
