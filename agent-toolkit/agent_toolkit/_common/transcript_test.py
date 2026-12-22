"""agent-toolkit/agent_toolkit/_common/transcript.py のテスト。"""

import json
import pathlib

import pytest

from agent_toolkit._common.transcript import (
    queued_prompt_text,
    read_transcript_lines,
)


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
