from __future__ import annotations

import pytest

from agent_toolkit._common.bash_invocations import bash_commands
from agent_toolkit._common.shell_tokens import is_agents_wait_command
from agent_toolkit._testing import cli_examples


@pytest.mark.parametrize(
    "command",
    ["cat 'a;b>c|d.md'", 'cat "a;b>c|d.md"', "cat a\\;b\\>c\\|d.md", "cat 'a;'b'>c|d.md'"],
)
def test_quoted_operators_are_data_for_every_consumer(command: str) -> None:
    assert bash_commands(command) == [("cat", "a;b>c|d.md")]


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
    assert bash_commands(command) == [arguments]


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
    assert any(map(is_agents_wait_command, bash_commands(command))) is expected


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
