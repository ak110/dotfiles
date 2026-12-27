import json
import pathlib

import pytest

from agent_toolkit._common import session_state
from agent_toolkit._hooks.user_prompt_submit_test import _run_subcommand
from agent_toolkit._testing.hook_input_contract import build_hook_input

_SOURCE = "permission_denial_notice"
_SEND = "mcp__plugin_agent-toolkit_agents_server__send_to_user"


def _hook(command: str, root: pathlib.Path, **payload: object) -> dict:
    event_name = str(payload["hook_event_name"])
    built = build_hook_input(event_name, host="claude-code", session_id="denial-fixture", cwd=str(root), **payload)
    result = _run_subcommand(command, built, state_dir=root)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout) if result.stdout else {}


def _denial(root: pathlib.Path, **payload: object) -> None:
    assert not _hook(
        "posttooluse",
        root,
        hook_event_name="PermissionDenied",
        tool_name="REPL",
        tool_input={"code": "console.log('test')"},
        **payload,
    )


def _allow_ask_user_once() -> None:
    session_state.update_state(
        "denial-fixture",
        lambda state: {**state, "ask_user_review_unavailable_reason": "拒否案内テストのためレビュー起動を省略"},
    )


@pytest.mark.parametrize("tool_name", ["AskUserQuestion", _SEND])
def test_denied_repl_provides_approval_guidance_before_next_user_facing_call(tmp_path: pathlib.Path, tool_name: str) -> None:
    _denial(tmp_path, tool_use_id="repl_denied")
    if tool_name == "AskUserQuestion":
        _allow_ask_user_once()
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": {}}
    output = _hook("pretooluse", tmp_path, **payload)["hookSpecificOutput"]
    assert output.get("permissionDecision") != "deny"
    guidance = output["additionalContext"]
    assert "前の`REPL`の呼び出しをホストが拒否した" in guidance
    assert "handle-permission-denial/SKILL.md" in guidance and "共通判断" in guidance
    assert "偽陽性と判断できる拒否への対応" in guidance, "再試行の可否と、実行後の再発防止を定める節を指す"
    for choice in ("偽陽性として実行を承認する", "該当の操作を撤回する", "サブエージェント側でレビューを終えてから判断する"):
        assert choice not in guidance, "選択肢はスキルの1か所だけに置き、通知へ写さない"
    if tool_name == "AskUserQuestion":
        _allow_ask_user_once()
    assert _SOURCE not in str(_hook("pretooluse", tmp_path, **payload))
    assert _SOURCE not in str(_hook("stop", tmp_path, hook_event_name="Stop"))


def test_denial_warning_does_not_require_response_label(tmp_path: pathlib.Path) -> None:
    _denial(tmp_path)
    bash = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "pwd"}}
    warning = _hook("pretooluse", tmp_path, **bash)["hookSpecificOutput"]
    assert warning.get("permissionDecision") != "deny"
    assert f'source="{_SOURCE}" kind="warn"' in warning["additionalContext"]
    assert _SOURCE not in str(_hook("pretooluse", tmp_path, **bash))
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "attachment",
                "uuid": "first-warning",
                "attachment": {
                    "type": "hook_additional_context",
                    "content": [warning["additionalContext"]],
                    "hookEvent": "PreToolUse",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _allow_ask_user_once()
    question = {
        "hook_event_name": "PreToolUse",
        "tool_name": "AskUserQuestion",
        "tool_input": {},
        "transcript_path": str(transcript),
    }
    output = _hook("pretooluse", tmp_path, **question).get("hookSpecificOutput", {})
    assert output.get("permissionDecision") != "deny"


@pytest.mark.parametrize("delegated", [False, True])
def test_stop_handles_denial_once_and_ignores_ordinary_output(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, delegated: bool
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1" if delegated else "0")
    _hook(
        "posttooluse",
        tmp_path,
        hook_event_name="PostToolUse",
        tool_name="Bash",
        tool_input={"command": "pwd"},
        tool_response="Destructive or Unwanted Actions",
    )
    assert _SOURCE not in str(_hook("stop", tmp_path, hook_event_name="Stop"))
    _denial(tmp_path)
    stopped = _hook("stop", tmp_path, hook_event_name="Stop")
    assert "decision" not in stopped and _SOURCE in stopped["systemMessage"]
    if delegated:
        assert "委譲元へ報告し" in stopped["systemMessage"] and "AskUserQuestion" not in stopped["systemMessage"]
    else:
        assert "偽陽性と判断できる拒否への対応" in stopped["systemMessage"]
    assert _SOURCE not in str(_hook("stop", tmp_path, hook_event_name="Stop", stop_hook_active=True))


def test_subagent_denial_is_not_consumed_by_main(tmp_path: pathlib.Path) -> None:
    _denial(tmp_path, agent_id="worker")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}}
    assert _SOURCE not in str(_hook("pretooluse", tmp_path, **payload))
    warning = _hook("pretooluse", tmp_path, agent_id="worker", **payload)["hookSpecificOutput"]["additionalContext"]
    assert "委譲元へ報告し" in warning and "AskUserQuestion" not in warning


@pytest.mark.parametrize("delegated", [False, True])
def test_cancelled_classifier_review_guides_a_single_isolated_retry(tmp_path, monkeypatch, delegated):
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1" if delegated else "0")
    _denial(
        tmp_path,
        tool_use_id="cancelled",
        reason="The classifier gave no verdict: another call in this response was changed after auto mode reviewed it",
    )
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "pwd"}}
    result = _hook("pretooluse", tmp_path, **payload)["hookSpecificOutput"]
    assert result.get("permissionDecision") != "deny"
    warning = result["additionalContext"]
    assert "前の`REPL`の呼び出しは" in warning
    assert "判定を取り消した" in warning
    assert "この呼び出しへの拒否ではない" in warning
    assert "単独の応答で1回だけ" in warning
    assert "既に出し直した場合は追加の操作は不要" in warning
    assert not any(text in warning for text in ("偽陽性と判断できる拒否への対応", "委譲元へ報告し", "AskUserQuestion"))
    assert _SOURCE not in str(_hook("pretooluse", tmp_path, **payload))


def test_permission_denied_records_raw_reason_in_pending_state(tmp_path: pathlib.Path) -> None:
    raw_reason = "The server-side auto mode classifier gave no verdict for Bash: custom-reason"
    assert not _hook(
        "posttooluse",
        tmp_path,
        hook_event_name="PermissionDenied",
        tool_name="Bash",
        tool_input={"command": "pwd"},
        tool_use_id="raw-reason-id",
        reason=raw_reason,
    )
    state_files = list(tmp_path.rglob("*.json"))
    recorded = [
        entry
        for path in state_files
        for entry in (json.loads(path.read_text(encoding="utf-8")).get("pending_permission_denials") or [])
        if isinstance(entry, dict) and entry.get("tool_use_id") == "raw-reason-id"
    ]
    assert len(recorded) == 1
    assert recorded[0]["tool"] == "Bash"
    assert recorded[0]["reason"] == raw_reason


@pytest.mark.parametrize(
    ("identifier", "error", "cancelled"), [("denied", True, True), ("other", True, False), ("denied", False, False)]
)
def test_classifier_unavailable_requires_matching_cancellation_result(tmp_path, identifier, error, cancelled):
    transcript = tmp_path / "transcript.jsonl"
    _denial(tmp_path, tool_use_id="denied", reason="Classifier unavailable")
    block = {
        "type": "tool_result",
        "tool_use_id": identifier,
        "is_error": error,
        "content": "The server-side auto mode classifier gave no verdict for REPL: "
        "another call in this response was changed after auto mode reviewed it",
    }
    transcript.write_text(json.dumps({"type": "user", "message": {"content": [block]}}) + "\n", encoding="utf-8")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}, "transcript_path": str(transcript)}
    warning = _hook("pretooluse", tmp_path, **payload)["hookSpecificOutput"]["additionalContext"]
    assert "前の`REPL`" in warning
    assert ("判定を取り消した" in warning) is cancelled
    assert ("単独の応答で1回だけ" in warning) is cancelled
    assert ("既に出し直した場合は追加の操作は不要" in warning) is cancelled
    assert _SOURCE not in str(_hook("pretooluse", tmp_path, **payload))


@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.parametrize(
    ("content", "reissue"),
    [
        (
            "This is not a judgement against REPL. Repeat the identical REPL call once now; it will be reviewed with the "
            "repository it runs in. (The server-side auto mode classifier was not told about that repository, so that review "
            "does not count.)",
            True,
        ),
        (
            "The server-side auto mode classifier gave no verdict (error), so auto mode cannot determine the safety of REPL. "
            "This is a transient failure of the check, not a judgment about the action: a later response may get a verdict. "
            "You may try the action again once, as-is.",
            True,
        ),
        ("The server-side auto mode classifier gave no verdict (it skipped this action). Don't retry it.", False),
        ("Permission for this action was denied.", False),
    ],
    ids=["repository", "error", "skipped", "denied"],
)
def test_reissuable_response_guides_one_identical_retry(tmp_path, monkeypatch, delegated, content, reissue):
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1" if delegated else "0")
    transcript = tmp_path / "transcript.jsonl"
    _denial(tmp_path, tool_use_id="denied", reason="Classifier unavailable")
    block = {
        "type": "tool_result",
        "tool_use_id": "denied",
        "is_error": True,
        "content": content,
    }
    transcript.write_text(json.dumps({"type": "user", "message": {"content": [block]}}) + "\n", encoding="utf-8")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}, "transcript_path": str(transcript)}
    warning = _hook("pretooluse", tmp_path, **payload)["hookSpecificOutput"]["additionalContext"]
    assert "前の`REPL`の呼び出し" in warning
    prohibition = "再試行をしないでください" if delegated else "偽陽性と判断できる拒否への対応"
    assert (prohibition in warning) is not reissue
    assert ("同じ呼び出しを変えずに1回だけ出し直してください" in warning) is reissue
    assert ("通常の拒否として扱ってください" in warning) is reissue
    assert "判定を取り消した" not in warning
    assert _SOURCE not in str(_hook("pretooluse", tmp_path, **payload))
