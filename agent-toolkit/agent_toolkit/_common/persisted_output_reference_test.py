import pytest

from agent_toolkit._common import message_format, persisted_output_reference


@pytest.mark.parametrize("case", ["ordinary", "claude", "quoted-claude"])
def test_reference_ignores_quoted_notice_and_preview(tmp_path, case):
    quoted = tmp_path / "quoted.txt"
    actual = tmp_path / "actual.txt"
    quote = f"{persisted_output_reference.CODEX_NOTICE_REFERENCE_PREFIX}{quoted}"
    claude = (
        f"{persisted_output_reference.PERSISTED_OUTPUT_PREFIX}\n"
        f"Output too large (8KB). Full output saved to: {actual}\n\nPreview:\n{quote}\n</persisted-output>"
    )
    body = (
        claude
        if case == "claude"
        else message_format.auto_message(
            "入力の引用:\n```text\n" + (quote if case == "ordinary" else claude) + "\n```",
            source="pretooluse",
            kind="warn",
        )
    )
    assert persisted_output_reference.reference_path(body) == (actual if case == "claude" else None)


@pytest.mark.parametrize(("inline", "expected"), [("先頭通知", True), ("", False)])
def test_codex_details_reference_separates_inline_body_from_trailing_reference(tmp_path, inline, expected):
    saved = tmp_path / "details.md"
    reference = message_format.auto_message(
        f"{persisted_output_reference.CODEX_NOTICE_REFERENCE_PREFIX}{saved}\n保存した通知を取得し、必要な対処を行ってください。",
        source="pretooluse",
        kind="warn",
    )
    notice = message_format.auto_message(inline, source="read-delivery", kind="warn") if inline else ""
    result = persisted_output_reference.codex_details_reference(f"{notice}\n\n{reference}")

    assert (result == (notice, saved)) is expected
    if not expected:
        assert persisted_output_reference.reference_path(reference) == saved


@pytest.mark.parametrize("with_actual", [True, False])
def test_codex_details_reference_ignores_reference_quoted_in_notice(tmp_path, with_actual):
    quoted_path = tmp_path / "quoted.md"
    actual_path = tmp_path / "actual.md"

    def reference(path):
        return message_format.auto_message(
            f"{persisted_output_reference.CODEX_NOTICE_REFERENCE_PREFIX}{path}", source="pretooluse", kind="warn"
        )

    notice = message_format.auto_message(
        "入力の引用:\n```text\n" + reference(quoted_path) + "\n```", source="read-delivery", kind="warn"
    )
    body = f"{notice}\n\n{reference(actual_path)}" if with_actual else notice
    result = persisted_output_reference.codex_details_reference(body)

    assert result == ((notice, actual_path) if with_actual else None)
