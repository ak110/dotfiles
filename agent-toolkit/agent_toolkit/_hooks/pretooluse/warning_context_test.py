"""PreToolUseの警告一覧整形を検証する。"""

import pathlib

import pytest

from agent_toolkit._hooks.message_format import llm_notice
from agent_toolkit._hooks.pretooluse import warning_context
from agent_toolkit._hooks.pretooluse.warning_context import format_warning_context


@pytest.mark.parametrize(
    ("warnings", "expected"),
    [
        (["一件目"], "一件目"),
        (["一件目", "二件目"], "警告: 2件\n\n一件目\n\n二件目"),
        (["一件目", "二件目", "三件目"], "警告: 3件\n\n一件目\n\n二件目\n\n三件目"),
    ],
)
def test_format_warning_context(warnings: list[str], expected: str) -> None:
    assert format_warning_context(warnings) == expected


def test_preformatted_context_is_recounted_without_nested_header() -> None:
    first = llm_notice("first", "hook", tag="warn")
    second = llm_notice("second", "hook", tag="warn")
    third = llm_notice("third", "hook", tag="warn")
    combined = format_warning_context([first, second])

    assert format_warning_context([third, combined]) == f"警告: 3件\n\n{third}\n\n{first}\n\n{second}"


@pytest.mark.parametrize("failure", ["session", "write", "length"])
def test_unavailable_saved_notice_names_read_operation_and_missing_input(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(warning_context.managed_temp, "resolve_session_temp", lambda _session: tmp_path)

    def fail_write(*_args, **_kwargs):
        raise OSError("試験用の書込失敗")

    if failure == "write":
        monkeypatch.setattr(warning_context, "atomic_write", fail_write)
    result = warning_context.bounded_codex_context(
        "未配送の通知本文" * 1000,
        session_id="" if failure == "session" else "notice-failure",
        reserved_bytes=1900 if failure == "length" else 0,
    )
    assert "`agent-toolkit:run-commands/references/managed-temp.md`" in result
    assert "SKILL.md" not in result
    assert "cat --" not in result and "Get-Content -LiteralPath" not in result
    assert "未配送の通知本文" not in result


def test_codex_writes_one_addressable_copy_and_reuses_it(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(warning_context.managed_temp, "resolve_session_temp", lambda _sid: tmp_path)
    context = "長い通知" * 1000
    writes: list[pathlib.Path] = []
    write = warning_context.atomic_write

    def count_write(path: pathlib.Path, body: str) -> None:
        writes.append(path)
        write(path, body)

    monkeypatch.setattr(warning_context, "atomic_write", count_write)
    too_long = warning_context.bounded_codex_context(context, session_id="reuse", reserved_bytes=1900)
    assert "未配送" in too_long
    assert not writes
    first = warning_context.bounded_codex_context(context, session_id="reuse")
    second = warning_context.bounded_codex_context(context, session_id="reuse")
    (saved,) = tmp_path.glob("*.md")
    assert writes == [saved]
    assert first == second and str(saved) in first
