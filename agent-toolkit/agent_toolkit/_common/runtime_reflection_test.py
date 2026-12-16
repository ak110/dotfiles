from agent_toolkit._common import runtime_inserted


def test_reflection_candidate_examples_and_source_positions():
    marker = "振り返り候補: 本物"
    report = "\n".join(
        [
            "> " + marker,
            "```md",
            marker,
            "    ```",
            marker,
            "```txt",
            marker,
            "```",
            "- ~~~md",
            "  " + marker,
            "  ~~~",
            "    " + marker,
            "- " + marker,
        ]
    )
    assert list(runtime_inserted.reflection_candidate_lines(report)) == [(12, marker)]
