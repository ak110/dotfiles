import pytest

from agent_toolkit._common.codex_execution_inputs import command_input_observations


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("`echo\thi`", "echo\thi"),
        ('`echo \\"hi\\"`', 'echo "hi"'),
        ("`echo \\`date\\``", "echo `date`"),
        ("`one\r\ntwo\rthree`", "one\ntwo\nthree"),
        ("`echo \\${HOME}`", "echo ${HOME}"),
        ("`a\\\nb`", "ab"),
        ("`\\u{1F600}\\x41\\u3042`", "😀Aあ"),
        ("\"\\uD83D\\uDE00 \\'x\\'\"", "😀 'x'"),
        ("'echo \"hi\"\\n'", 'echo "hi"\n'),
        ("`echo ${name}`", None),
        ("`\\u12`", None),
        ("`\\1`", None),
        ('"one\ntwo"', None),
        ("name", None),
    ],
)
def test_only_static_javascript_strings_are_decoded(literal: str, expected: str | None) -> None:
    (row,) = command_input_observations("exec", f"tools.exec_command({{cmd: {literal}}})")
    assert row["command"] == expected


def test_input_keeps_the_whole_call_with_a_second_argument() -> None:
    call = 'tools.exec_command({cmd: "echo hi"}, {timeout: 10})'
    (row,) = command_input_observations("exec", f"await {call};")
    assert row["command"] == "echo hi"
    assert row["input"] == call
