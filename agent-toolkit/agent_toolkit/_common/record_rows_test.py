import json

import pytest

from agent_toolkit._common.record_rows import Skipped, decode_row, lost, rows, split_joined_line

_NEXT_RECORD = b'{"type":"user","uuid":"u2"}'
_RECORD_WITH_SESSION = b'{"type":"user","uuid":"u2","sessionId":"s"}'
_NESTED_HEAD = b'{"type":"assistant","message":{"content":[{"type":"text","text":"x"}'


@pytest.mark.parametrize(
    ("line", "expected_start"),
    [
        (b'{"type":"assistant","message":"ab' + _NEXT_RECORD, 33),
        (b'{"type":"assistant","message":"\xe3\x81' + _NEXT_RECORD, 33),
        (_NESTED_HEAD + _NEXT_RECORD, len(_NESTED_HEAD)),
        (_NESTED_HEAD, None),
        (b'{"type":"x","status":{"clean":' + _RECORD_WITH_SESSION, 30),
        (b'{"type":"x","status":{"clean":' + _NEXT_RECORD, None),
        (b'{"type":"a"}' + _NEXT_RECORD, None),
        (b'{"type":"assistant","message":"ab{"uuid":"u2"}', None),
    ],
)
def test_split_joined_line_separates_only_fragment_and_record(line: bytes, expected_start: int | None) -> None:
    result = split_joined_line(line)
    if expected_start is None:
        assert result is None
    else:
        assert result is not None
        assert result[0] == expected_start
        assert result[1] == json.loads(line[expected_start:])


@pytest.mark.cpu_limit(
    2.75,
    reason=(
        "5万objectと深さ2万のbytesで線形処理と分割結果を確認し、小入力では検出できない二次処理を識別する（Linux CI C"
        "PU合計最大1.226秒）。"
    ),
)
def test_split_joined_line_handles_long_lines_without_quadratic_cost() -> None:

    fragment = b'{"type":"x","l":[' + b",".join(b'{"type":"t","v":%d}' % i for i in range(50000))
    assert split_joined_line(fragment) is None
    assert split_joined_line(fragment + _NEXT_RECORD) == (len(fragment), {"type": "user", "uuid": "u2"})

    deep = b'{"a":' * 20000
    assert split_joined_line(deep) is None
    assert split_joined_line(deep + _RECORD_WITH_SESSION) is None


def _codex(ordinal: int, text: str = "x") -> bytes:
    entry = {"timestamp": "t", "ordinal": ordinal, "type": "event_msg", "payload": {"type": "agent_message", "message": text}}
    return json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode()


_PARTIAL = _codex(4, "本文")[:-6]


@pytest.mark.parametrize(
    ("lines", "read", "skipped"),
    [
        pytest.param(
            [_codex(3), b"{broken", b"[]", _codex(4)], [1, 4], [(2, "unreadable"), (3, "unreadable")], id="unreadable"
        ),
        pytest.param([_codex(3), _PARTIAL, b"", _codex(4, "本文")], [1, 4], [(2, "superseded")], id="rewritten-partial"),
        pytest.param([_codex(3), _PARTIAL, _codex(4, "別")], [1, 3], [(2, "unreadable")], id="different-row-follows"),
        pytest.param([_codex(3), _PARTIAL], [1], [(2, "unreadable")], id="partial-at-end"),
        pytest.param([_codex(3), b"\0\0ab", b"\0c", _codex(4)], [1, 4], [(2, "zero-filled"), (3, "zero-filled")], id="zeros"),
        pytest.param([_codex(3), b"\0\0ab", _codex(5)], [1, 3], [(2, "unreadable")], id="zeros-over-a-lost-row"),
        pytest.param([_PARTIAL + _codex(5)], [1], [(1, "joined")], id="joined"),
    ],
)
@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_every_readable_row_is_read_and_loss_is_reported(
    lines: list[bytes], read: list[int], skipped: list[tuple[int, str]], ending: bytes
) -> None:
    found: list[Skipped] = []
    data = ending.join(lines) + ending
    assert [row.number for row in rows(data, skipped=found)] == read
    assert [(item.number, item.reason) for item in found] == skipped
    assert lost(found) == sum(reason in {"joined", "unreadable"} for _, reason in skipped)
    assert [row.entry for row in rows(iter(data.splitlines(keepends=True)))] == [row.entry for row in rows(data)]


@pytest.mark.parametrize(
    ("line", "text"),
    [
        (b'{"text":"\\ud83d"}', "\ufffd"),
        (b'{"text":"\\uD83D\\uDE00"}', "\U0001f600"),
        (b'{"text":"a\xffb"}', "a\ufffdb"),
        ('{"text":"前\u2028後"}'.encode(), "前\u2028後"),
    ],
    ids=["lone-surrogate", "surrogate-pair", "invalid-utf8", "line-separator"],
)
def test_decoded_text_can_always_be_saved(line: bytes, text: str) -> None:
    entry = decode_row(line)
    assert entry == {"text": text}
    json.dumps(entry, ensure_ascii=False).encode()
