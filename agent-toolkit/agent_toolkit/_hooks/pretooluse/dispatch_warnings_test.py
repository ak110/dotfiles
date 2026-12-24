"""dispatch_warningsの契約テスト。"""

import pathlib
import textwrap

import pytest

from agent_toolkit import hook
from agent_toolkit._hooks.pretooluse import dispatch as pretooluse
from agent_toolkit._testing.dispatch_support import _existing_work_contract as _existing_work_contract
from agent_toolkit._testing.pretooluse_support import (
    _additional_context,
    _plan_file_state_env,
    _run,
    _stderr_warn_offenders,
    _write_session_state,
)


@pytest.mark.parametrize("module_name", sorted(hook._SUBCOMMANDS))  # noqa: SLF001
def test_warn_notices_are_not_written_to_stderr(module_name: str) -> None:
    package_dir = pathlib.Path(pretooluse.__file__).parent
    if module_name == "pretooluse":
        source = "\n".join(
            path.read_text(encoding="utf-8") for path in sorted(package_dir.glob("*.py")) if not path.name.endswith("_test.py")
        )
    else:
        source = (package_dir.parent / f"{module_name}.py").read_text(encoding="utf-8")
    offenders = _stderr_warn_offenders(source)
    if module_name == "pretooluse":
        assert offenders == []
    else:
        assert offenders == [], module_name


def test_stderr_warn_offenders_detects_indirect_binding() -> None:
    source = textwrap.dedent(
        """\
        import sys


        def _llm_notice(text, tag):
            return f"{tag}: {text}"


        def _compose_notice():
            return _warn_remote_change()


        def _warn_remote_change():
            return _llm_notice("body", tag="warn")


        def main():
            notice = _compose_notice()
            print(notice, file=sys.stderr)
            print("plain", file=sys.stderr)
        """
    )
    expected_lineno = source.splitlines().index("    print(notice, file=sys.stderr)") + 1
    assert _stderr_warn_offenders(source) == [expected_lineno]


def test_second_removable_warning_is_suppressed(tmp_path: pathlib.Path) -> None:
    payload = {
        "tool_name": "Write",
        "tool_input": {"file_path": str(tmp_path / "new.ps1"), "content": "本文\n"},
        "session_id": "dispatch-repeated-removable-warning",
    }
    environment = _plan_file_state_env(tmp_path)
    _write_session_state(
        tmp_path,
        "dispatch-repeated-removable-warning",
        {},
    )

    first = _run(payload, env_overrides=environment)
    second = _run(payload, env_overrides=environment)

    assert first.returncode == 0
    assert second.returncode == 0
    assert "CRLF" in _additional_context(first)
    assert _additional_context(second) == ""
    assert second.stderr == ""


def test_masked_clock_warning_is_left_to_successful_display():
    tool = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
    args = {"message": "時刻の表記例は15:2x。"}
    decision = pretooluse._decide({"session_id": "clock-display"}, tool, args, "clock-display", is_codex=False)
    assert decision.allow
    assert not decision.context
    assert not decision.notices


def test_send_rejection_with_body_and_reference_blocks_cleanly() -> None:
    tool = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
    payload = {"session_id": "send-conflict"}
    args = {"message": "本文", "body_ref": "fixture-body-ref"}
    result = pretooluse._decide(payload, tool, args, "send-conflict", is_codex=False)
    assert result.block and not result.context
