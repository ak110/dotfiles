"""dispatch_warningsの契約テスト。"""

import json
import pathlib
import textwrap

import pytest

from agent_toolkit import hook
from agent_toolkit._hooks.pretooluse import dispatch as pretooluse
from agent_toolkit._hooks.pretooluse.decision import Decision
from agent_toolkit._testing.dispatch_support import _existing_work_contract as _existing_work_contract
from agent_toolkit._testing.pretooluse_support import (
    _additional_context,
    _plan_file_state_env,
    _run,
    _stderr_warn_offenders,
    _write_session_state,
)


@pytest.mark.parametrize("pending", [False, True])
def test_pending_background_output_read_distinguishes_progress_from_result(monkeypatch, tmp_path, pending):
    output = tmp_path / "background-output.log"
    output.write_text("途中の出力", encoding="utf-8")
    _write_session_state(tmp_path, "pending-output-read", {"background_task_ids": ["task-1"]})
    monkeypatch.setattr(
        pretooluse._background_task_outputs,
        "pending_task_output_paths",
        lambda *_args: {str(output)} if pending else set(),
    )
    result = _run(
        {
            "tool_name": "Bash",
            "tool_input": {"command": f"cat -- {output}"},
            "session_id": "pending-output-read",
            "transcript_path": str(tmp_path / "transcript.jsonl"),
        },
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0 and not result.stderr
    context = _additional_context(result)
    assert ("途中経過は進捗の材料に限ってください" in context) is pending
    assert ("同じ出力ファイルを全量読み直して" in context) is pending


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
        "tool_input": {"file_path": str(tmp_path / "uv.lock"), "content": "version = 1\n"},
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
    assert "uv add" in _additional_context(first)
    assert _additional_context(second) == ""
    assert second.stderr == ""


def test_irremovable_warning_does_not_advance_removable_repeat_count(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    def emit_controlled_warning(_tool_name: str, tool_input: dict, _cwd: str, _payload: dict) -> Decision:
        notice = pretooluse._llm_notice(  # noqa: SLF001
            "controlled warning",
            tag=pretooluse._WARN_TAG,  # noqa: SLF001
            fix="retry",
            removable_cause=bool(tool_input["removable"]),
        )
        return Decision(context=notice)

    monkeypatch.setattr(pretooluse, "_decide_edit_tool", emit_controlled_warning)

    def run(removable: bool) -> int:
        return pretooluse.main(
            json.dumps(
                {
                    "tool_name": "SyntheticEdit",
                    "tool_input": {"removable": removable},
                    "session_id": "dispatch-mixed-removability",
                }
            )
        )

    irremovable = run(False)
    first_removable = run(True)
    second_removable = run(True)

    captured = capsys.readouterr()
    assert irremovable == 0
    assert first_removable == 0
    assert second_removable == 0
    assert "この通知は同一セッションで2件目である" not in captured.out
    assert captured.out.count("controlled warning") == 1
    assert captured.err == ""


def test_masked_clock_warning_is_left_to_successful_display():
    tool = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
    args = {"message": "時刻の表記例は15:2x。"}
    decision = pretooluse._decide({"session_id": "clock-display"}, tool, args, "clock-display", is_codex=False)
    assert decision.allow
    assert not decision.context
    assert not decision.notices


@pytest.mark.parametrize("input_kind", ["message", "body_ref"])
@pytest.mark.parametrize(
    "body, warns",
    [
        ("既存の条文で足りるため、再発防止のWIは作らない。", True),
        ("今後の受け取りでは、終了行を切らずに全文読みます。", True),
        ("表示例を修正しました。別件の待機結果を読み違えた件は今後気を付けます。", True),
        ("表示例を修正しました。今後の受け取りでは、終了行を切らずに全文読みます。", True),
        ("案内を先頭に表示するよう修正しました。今後の受け取りでは、終了行を切らずに全文読みます。", False),
        ("待機結果とは別に、READMEの表示例を修正しました。今後の受け取りでは、終了行を切らずに全文読みます。", True),
        ("- 案内を先頭に表示するよう修正しました。今後の受け取りでは、終了行を切らずに全文読みます。", False),
        ("- 今後の受け取りでは、終了行を切らずに全文読みます。", True),
        ("待機結果の表示順を修正しました。今後の受け取りでは、終了行を切らずに全文読みます。", False),
        ("待機結果の表示を、交代案内が先に出るよう修正しました。今後の受け取りでは、終了行を切らずに全文読みます。", False),
    ],
)
def test_send_advises_against_skipping_prevention_without_changing_input(monkeypatch, input_kind, body, warns):
    tool = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
    args = {input_kind: body if input_kind == "message" else "fixture-body-ref"}
    monkeypatch.setattr(pretooluse, "load_body_reference", lambda *_args: body)
    payload = {"session_id": "send-prevention"}
    result = pretooluse._decide(payload, tool, args, "send-prevention", is_codex=False)
    assert result.allow and result.block is None
    assert any('<atk-auto source="norm_excuse_gate" kind="warn">' in item for item in result.notices) == warns
    assert result.updated_input == ({"message": body} if input_kind == "body_ref" else None)


def test_send_rejection_with_body_and_reference_does_not_emit_prevention_warning():
    tool = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
    payload = {"session_id": "send-prevention"}
    args = {"message": "既存の条文で足りる。", "body_ref": "fixture-body-ref"}
    result = pretooluse._decide(payload, tool, args, "send-prevention", is_codex=False)
    assert result.block and not result.context


@pytest.mark.parametrize("tool", ["AskUserQuestion", "ExitPlanMode"])
@pytest.mark.parametrize("quoted", [False, True])
def test_user_facing_tools_warn_without_denying_or_changing_input(
    tool: str, quoted: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    phrase = "既存の条文で足りる"
    text = f"「{phrase}」では再発防止にならない。" if quoted else f"{phrase}ため、再発防止のWIは作らない。"
    args = {"questions": [{"question": f"確認区分: 選好: 対象範囲\n{text}"}]} if tool == "AskUserQuestion" else {"plan": text}
    payload = {"session_id": "quoted-warning", "tool_name": tool, "tool_input": args}
    assert pretooluse.main(json.dumps(payload)) == 0
    out = capsys.readouterr().out
    specific = json.loads(out)["hookSpecificOutput"] if out else {}
    assert specific.get("permissionDecision") != "deny" and not specific.get("updatedInput")
    assert ('<atk-auto source="norm_excuse_gate" kind="warn">' in specific.get("additionalContext", "")) is not quoted


@pytest.mark.parametrize("tool", ["AskUserQuestion", "ExitPlanMode", "mcp__plugin_agent-toolkit_agents_server__send_to_user"])
def test_user_facing_warning_does_not_repeat_same_content(tmp_path, tool: str) -> None:
    def deliver(text: str, call: str) -> bool:
        match tool:
            case "AskUserQuestion":
                inputs = {"questions": [{"question": f"確認区分: 選好: 対象範囲\n{text}"}]}
            case "ExitPlanMode":
                inputs = {"plan": text}
            case _:
                inputs = {"message": text}
        payload = {
            "session_id": "independent-prevention-requests",
            "tool_name": tool,
            "tool_input": inputs,
            "tool_use_id": call,
        }
        result = _run(payload, env_overrides=_plan_file_state_env(tmp_path))
        assert result.returncode == 0 and not result.stderr
        output = json.loads(result.stdout or "{}").get("hookSpecificOutput", {})
        assert output.get("permissionDecision") != "deny" and not output.get("updatedInput")
        return '<atk-auto source="norm_excuse_gate" kind="warn">' in _additional_context(result)

    text = "既存の条文で足りるため対策しない。"
    assert deliver(text, "call-a")
    assert not deliver(text, "call-a")
    assert not deliver(text, "call-b")
    assert not deliver("今回は実際に通る試行を記録しました。", "call-c")
    assert not deliver(text, "call-d")


@pytest.mark.parametrize(
    ("command", "warns"),
    [
        ("uv run --frozen pyfltr run --short-static app/main.py docs/SKILL.md", True),
        ("pyfltr run --short-static 'a b.py'", True),
        ("pyfltr run --short-static Makefile", True),
        ("pyfltr run --short-static local.check sample.py", False),
        ("pyfltr run --short-static custom.py sample.py", False),
        ("pyfltr run --short-static checks-mine.py sample.py", False),
        ("pyfltr run --short-static local/check sample.py", False),
        ("pyfltr run --work-dir sub --short-static other.py sample.py", False),
        ("pyfltr run --work-dir=sub --short-static Localfile", False),
        ("pyfltr run --work-dir sub --short-static Makefile", True),
        ("cd sub && uv run --directory deeper pyfltr run --short-static Deepfile", True),
        ("pyfltr run --short-static missing.py", True),
        ("uv run --directory sub pyfltr run --short-static Localfile", True),
        ("uv --directory sub run pyfltr run --short-static Makefile", False),
        ("pyfltr run --commands='ruff-check, local.check' --short-static 'local.check, ruff-check' sample.py", False),
        ("cd sub && pyfltr run --short-static Localfile", True),
        ("pyfltr run --short-static=ruff-check sample.py", False),
        ("pyfltr run --commands local.check --short-static local.check sample.py", False),
        ("pyfltr run --short-static local.check --commands=local.check sample.py", False),
        ("pyfltr run --short-static ruff-check sample.py", False),
        ("pyfltr run --short-static ruff-check,ty sample.py", False),
        ("pyfltr run -- --short-static sample.py", False),
        ("echo 'pyfltr run --short-static sample.py'", False),
        ("other run --short-static sample.py", False),
        ('pyfltr run --short-static "$unknown" sample.py', False),
    ],
)
def test_short_static_file_is_identified_before_running_pyfltr(tmp_path: pathlib.Path, command: str, warns: bool) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pyfltr.custom-commands."local.check"]\n[tool.pyfltr.custom-commands."custom.py"]\n'
        '[tool.pyfltr.custom-commands."local/check"]\n[tool.pyfltr.custom-commands."checks_mine.py"]\n',
        encoding="utf-8",
    )
    (tmp_path / "local.check").touch()
    (tmp_path / "custom.py").touch()
    (tmp_path / "ruff-check").touch()
    (tmp_path / "Makefile").touch()
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "Localfile").touch()
    (tmp_path / "sub" / "pyproject.toml").write_text('[tool.pyfltr.custom_commands."other.py"]\n', encoding="utf-8")
    (tmp_path / "sub" / "deeper").mkdir()
    (tmp_path / "sub" / "deeper" / "Deepfile").touch()
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path), "session_id": "short-static"}
    result = _run(payload, env_overrides=_plan_file_state_env(tmp_path))
    assert result.returncode == 0 and not result.stderr
    context = _additional_context(result)
    assert ("--short-static=<検査名> <ファイル>" in context) == warns
