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


def _system_entry(subtype: str = "turn_duration") -> dict:
    return {"type": "system", "subtype": subtype}


def _api_error_entry(text: str) -> dict:
    return {
        "type": "assistant",
        "isApiErrorMessage": True,
        "message": {"id": "err", "role": "assistant", "content": [_text_block(text)], "stop_reason": None},
    }


def _latest_cases() -> list[tuple[str, list[dict], list[str]]]:
    def reply(msg_id: str, text: str = "回答") -> dict:
        return _assistant_entry([_text_block(text)], msg_id=msg_id)

    sidechain = {**reply("side", "sub"), "isSidechain": True}
    return [
        ("single-turn", [_user_entry("質問"), reply("m1")], ["m1"]),
        ("same-id-parts", [_user_entry("質問"), reply("m1", "part1"), reply("m1", "part2")], ["m1", "m1"]),
        ("excludes-sidechain", [_user_entry("質問"), reply("m1"), sidechain], ["m1"]),
        ("stops-at-previous-user-turn", [reply("m0"), _user_entry("中断"), reply("m1")], ["m1"]),
        ("same-id-across-user-turn", [reply("m1", "前"), _user_entry("中断"), reply("m1", "後")], ["m1"]),
        ("caps-at-three", [_user_entry("質問"), *(reply("m1", text) for text in "abcd")], ["m1"] * 3),
        (
            "api-error-hides-earlier-reply",
            [reply("m0"), _user_entry("次の質問"), _api_error_entry("The API request failed."), _system_entry()],
            [],
        ),
    ]


@pytest.mark.parametrize(("entries", "expected"), [pytest.param(e, x, id=i) for i, e, x in _latest_cases()])
def test_iter_latest_assistant_messages(tmp_path: pathlib.Path, entries: list[dict], expected: list[str]) -> None:
    messages = list(iter_latest_assistant_messages(str(_write_transcript(tmp_path, entries))))
    assert [message["id"] for message in messages] == expected


def test_iter_latest_assistant_messages_tolerates_bad_input(tmp_path: pathlib.Path) -> None:
    assert not list(iter_latest_assistant_messages(""))
    assert not list(iter_latest_assistant_messages(str(tmp_path / "missing.jsonl")))
    transcript = tmp_path / "transcript.jsonl"
    reply = json.dumps(_assistant_entry([_text_block("回答")], msg_id="m1"), ensure_ascii=False)
    transcript.write_text(reply + "\nbroken json line\n", encoding="utf-8")
    assert [message["id"] for message in iter_latest_assistant_messages(str(transcript))] == ["m1"]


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
