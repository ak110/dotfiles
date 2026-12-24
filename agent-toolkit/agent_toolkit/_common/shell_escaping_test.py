import pytest

from agent_toolkit._common.bash_invocations import bash_commands


@pytest.mark.parametrize(
    "prefix",
    [r"echo \"", r"echo \'", r'echo "a\";b"', r"echo 'a\';", r"echo a\;b", r"echo a\&b", r"echo a\|b"],
)
def test_escaped_symbols_preserve_following_execution(prefix: str) -> None:
    command = prefix + "; atk wi adopt 20261030-120000-001.md"
    assert bash_commands(command)[-1] == ("atk", "wi", "adopt", "20261030-120000-001.md")


def test_escaped_separator_is_data() -> None:
    assert bash_commands(r"echo a\;atk wi adopt file.md") == [("echo", "a;atk", "wi", "adopt", "file.md")]
