import pathlib

import pytest

from agent_toolkit._common import record_tail


@pytest.mark.parametrize("block", [1, 2, 3, 5, 1024])
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("", []),
        ("途中", []),
        ("一\n", ["一"]),
        ("一\n二二\n\n三\n", ["三", "", "二二", "一"]),
        ("一\n二二\n途中", ["二二", "一"]),
        ("\n", [""]),
    ],
)
def test_lines_are_returned_newest_first_without_a_torn_last_line(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, block: int, content: str, expected: list[str]
) -> None:
    monkeypatch.setattr(record_tail, "_BLOCK_BYTES", block)
    path = tmp_path / "record.jsonl"
    path.write_bytes(content.encode())

    assert [line.decode() for line in record_tail.lines_from_end(path)] == expected
