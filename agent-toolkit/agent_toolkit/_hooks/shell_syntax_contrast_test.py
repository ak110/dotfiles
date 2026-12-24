from __future__ import annotations

import pytest

from agent_toolkit._common import shell_segments
from agent_toolkit._common.shell_tokens import is_agents_wait_command, join_words, split_words, strip_redirections
from agent_toolkit._testing import cli_examples


@pytest.mark.parametrize(
    "command",
    ["cat 'a;b>c|d.md'", 'cat "a;b>c|d.md"', "cat a\\;b\\>c\\|d.md", "cat 'a;'b'>c|d.md'"],
)
def test_quoted_operators_are_data_for_every_consumer(command: str) -> None:
    segments = shell_segments.extract_execution_segments(command)
    assert len(segments) == 1
    assert strip_redirections(segments[0].tokens) == ("cat", "a;b>c|d.md")
    assert tuple(split_words(join_words(segments[0].tokens))) == segments[0].tokens


@pytest.mark.parametrize(
    ("command", "arguments"),
    [
        ("echo '>' out", ("echo", ">", "out")),
        ("echo \\> out", ("echo", ">", "out")),
        ("echo > out", ("echo",)),
        ("echo >out", ("echo",)),
        ("echo 2>&1 x", ("echo", "x")),
        ("echo '2>&1' x", ("echo", "2>&1", "x")),
    ],
)
def test_redirections_are_removed_only_when_unquoted(command: str, arguments: tuple[str, ...]) -> None:
    (segment,) = shell_segments.extract_execution_segments(command)
    assert strip_redirections(segment.tokens) == arguments


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("atk agents wait", True),
        ("timeout 60 atk agents wait", True),
        ("bash -c 'atk agents wait'", True),
        ("echo 'atk agents wait'", False),
        ("echo atk agents wait", False),
        ("printf '%s' 'atk agents wait'; true", False),
    ],
)
def test_wait_collection_uses_segment_execution_positions(command: str, *, expected: bool) -> None:
    found = any(
        segment.resolved and is_agents_wait_command(segment.tokens)
        for segment in shell_segments.extract_execution_segments(command)
    )
    assert found is expected


@pytest.mark.parametrize(
    ("command", "argv"),
    [
        ("atk wi show 'a|b' | head", ["atk", "wi", "show", "a|b"]),
        ("atk wi show x > out", ["atk", "wi", "show", "x"]),
        ("atk wi show '>' # comment", ["atk", "wi", "show", ">"]),
        ("atk wi show x && echo done", ["atk", "wi", "show", "x"]),
    ],
)
def test_cli_examples_keep_quoted_operators(command: str, argv: list[str]) -> None:
    assert cli_examples.example_argv(command) == argv
