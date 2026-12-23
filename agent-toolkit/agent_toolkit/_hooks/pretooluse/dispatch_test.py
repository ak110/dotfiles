"""dispatchの契約テスト。"""

import io
import json
import pathlib
import sys

import pytest

from agent_toolkit import atk, hook
from agent_toolkit._common import session_state
from agent_toolkit._hooks.notice import NoticeText
from agent_toolkit._hooks.pretooluse import agent_checks
from agent_toolkit._hooks.pretooluse import dispatch as pretooluse
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.dispatch_support import _assert_plain_pass
from agent_toolkit._testing.dispatch_support import _existing_work_contract as _existing_work_contract
from agent_toolkit._testing.hook_output_contract import validate_hook_output
from agent_toolkit._testing.pretooluse_support import _plan_file_state_env, _run, _write_session_state


@pytest.mark.parametrize(
    ("tool_name", "command", "host", "expected_reason"),
    [
        (
            "Bash",
            "cat > record.md <<'EOF'\n作業記録\nEOF\npkill pytest",
            "claude-code",
            "パターン一致によるプロセス終了",
        ),
        ("PowerShell", "atk config temporary clear", "codex", "接続・課金の設定"),
        ("exec_command", "atk config temporary clear", "codex", "接続・課金の設定"),
        ("functions.exec_command", "atk config temporary clear", "codex", "接続・課金の設定"),
    ],
    ids=["bash", "powershell-classification", "exec_command", "functions.exec_command"],
)
def test_public_shell_denial_explains_unexecuted_command(
    tool_name: str, command: str, host: str, expected_reason: str, tmp_path: pathlib.Path
) -> None:
    payload = {"tool_name": tool_name, "tool_input": {"command": command}, "cwd": str(tmp_path)}
    if host == "codex":
        payload["turn_id"] = "codex-turn"

    result = _run(payload)

    assert result.returncode == 0 and not result.stderr
    output = json.loads(result.stdout)
    assert not validate_hook_output("PreToolUse", output, host=host)
    specific = output["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    reason = specific["permissionDecisionReason"]
    assert expected_reason in reason
    assert reason.count("全体が実行されていない") == 1
    assert "連結した他のコマンド" in reason
    assert "リダイレクトや出力オプションによるファイルの作成" in reason
    assert "前段が作るはずだったファイルの有無を確認" in reason
    if host == "claude-code":
        assert output["systemMessage"].count("全体が実行されていない") == 1
    else:
        assert "systemMessage" not in output


def test_public_commit_warns_about_missing_blank_line(tmp_path: pathlib.Path) -> None:
    git_repository.init_repository(tmp_path)
    result = _run(
        {
            "tool_name": "Bash",
            "tool_input": {"command": "git add a.md && git commit -m '件名\n本文'"},
            "cwd": str(tmp_path),
        },
        env_overrides={"AGENT_TOOLKIT_CONFIG_REPOSITORIES": json.dumps({str(tmp_path): {"edit": "allow"}})},
    )

    assert result.returncode == 0 and not result.stderr
    specific = json.loads(result.stdout)["hookSpecificOutput"]
    assert specific.get("permissionDecision") != "deny"
    reason = specific["additionalContext"]
    assert "件名と本文の間の空行" in reason


def test_repository_protection_denial_guidance_depends_on_tool(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(
        pretooluse.repository_protection,
        "path_restriction",
        lambda *args, **kwargs: NoticeText("対象リポジトリの編集は許可されていない。", "対象の編集可否を確認してください。"),
    )
    for tool_name, tool_input in (
        ("Bash", {"command": "git commit --amend"}),
        ("Edit", {"file_path": str(tmp_path / "a.md"), "old_string": "旧", "new_string": "新"}),
    ):
        result = _run({"tool_name": tool_name, "tool_input": tool_input, "cwd": str(tmp_path)})

        assert result.returncode == 0 and not result.stderr
        specific = json.loads(result.stdout)["hookSpecificOutput"]
        assert specific["permissionDecision"] == "deny"
        reason = specific["permissionDecisionReason"]
        assert "対象リポジトリの編集は許可されていない" in reason
        assert reason.count("全体が実行されていない") == (1 if tool_name == "Bash" else 0)


@pytest.mark.parametrize(
    ("command", "protected"),
    [
        ("atk config temporary set orchestrate_models codex:sol/medium", False),
        ("atk config temporary set --until 2099-01-01T00:00:00+09:00 review_models claude:opus/medium", False),
        ("atk config temporary clear review_models", False),
        ("atk config temporary set codex_payg_weekly_budget_usd 10", True),
        ("atk config temporary clear codex_payg_weekly_budget_usd", True),
        ("atk config temporary set claude_code_mode false", True),
        ("atk config temporary clear", True),
        ("atk config set review_model codex:sol", False),
        ("atk config set write_models agy:gemini-4-neon/medium", False),
        ("atk config set execute_models --clear", False),
        ("atk config allocation", False),
        ("atk config set claude_payg_weekly_budget_usd 10", True),
        ("atk config set claude_subscription_permitted false", False),
        ("atk config set claude_credits_permitted true", False),
        ("atk config set --account current claude_subscription_permitted false", False),
        ("atk config set claude_subscription_permitted false --account current", False),
        ("atk config set --account current claude_credits_permitted true", False),
        ("atk config set --account current claude_subscription_permitted --clear", False),
        ('atk config set account_settings \'{"claude:a": {"claude_subscription_permitted": "false"}}\'', True),
        ("atk config get --account current claude_subscription_permitted", False),
        ("atk config set --account current codex_auto_reset true", False),
        ("atk config set claude_code_mode false", True),
        ("cat <<EOF\n$(atk config set codex_payg_weekly_budget_usd 10)\nEOF", True),
        ('cat <<EOF\n$(printf %s "$(atk config set claude_payg_weekly_budget_usd 10)")\nEOF', True),
        ("cat <<'EOF'\n$(atk config set codex_payg_weekly_budget_usd 10)\nEOF", False),
        ("cat <<EOF\n$(atk config set session_review_auto_start false)\nEOF", False),
        *(
            (form.replace("CHANGE", "atk config set claude_payg_weekly_budget_usd 10"), True)
            for form in (
                "if true; then CHANGE; fi",
                "for i in 1; do CHANGE; done",
                "(CHANGE)",
                "{ CHANGE; }",
                "! CHANGE",
                "time CHANGE",
                "x=$(CHANGE)",
                "bash <<'E'\nCHANGE\nE",
                "cat <<'E' | bash -s\nCHANGE\nE",
                "main() { CHANGE; }; main",
                "function main { if true; then CHANGE; fi; }\nx=$(main)",
                "bash -c 'main() { CHANGE; }; main'",
                "exec CHANGE",
                'atk() { /x/scripts/atk "$@"; }; CHANGE',
                'atk() { /x/scripts/atk "$@"; }\nif true; then CHANGE; fi',
                "atk() { command atk \"$@\"; }; bash -c 'CHANGE'",
            )
        ),
        *(
            (form.replace("CHANGE", "atk config set claude_payg_weekly_budget_usd 10"), False)
            for form in (
                "echo 'CHANGE'",
                "grep -r 'CHANGE' docs",
                "cat > note.md <<'E'\nCHANGE\nE",
                "bash check.sh <<'E'\nCHANGE\nE",
                "loop() { loop; }; loop; echo CHANGE",
            )
        ),
        ("K=claude_payg_weekly_budget_usd; atk config set $K 10", True),
        ("K=review_models; atk config set $K codex:sol", False),
        ('atk config set "$K" 10', True),
        ('atk config get "$K"', False),
        ("atk config show", False),
        ("atk config set session_review_auto_start false", False),
        ('atk config update <<\'JSON\'\n{"action":"temporary-clear"}\nJSON', True),
        ('atk config update <<\'JSON\'\n{"action":"temporary-clear","key":"review_models"}\nJSON', True),
        *(
            (f'atk config update <<\'JSON\'\n{{"action":"{action}","key":"{key}","value":"x"}}\nJSON', protected)
            for action in ("clear", "temporary", "temporary-value", "temporary-remove")
            for key, protected in (("review_models", False), ("claude_payg_weekly_budget_usd", True))
        ),
        ('atk config update <<\'JSON\'\n{"action":"set","key":"review_models","value":"claude:opus/medium"}\nJSON', False),
        ('atk config update <<\'JSON\'\n{"action":"set","key":"session_review_auto_start","value":"false"}\nJSON', False),
        *(
            (form.replace("KEY", key), protected)
            for form in (
                'cd work && atk config update <<\'JSON\'\n{"action":"set","key":"KEY","value":"x"}\nJSON',
                'cat <<\'JSON\' | atk config update\n{"action":"set","key":"KEY","value":"x"}\nJSON',
                'atk config update <<< \'{"action":"set","key":"KEY","value":"x"}\'',
            )
            for key, protected in (("review_models", False), ("claude_payg_weekly_budget_usd", True))
        ),
        ('cd work && atk config update <<\'JSON\'\n{"action":"array-add","key":"x","value":"y"}\nJSON', False),
        ('atk config update <<\'JSON\' < request.json\n{"action":"set","key":"review_models","value":"x"}\nJSON', True),
        ("atk config update < request.json", True),
        ("cat request.json | atk config update", True),
        ('atk config update <<JSON\n{"action":"set","key":"$KEY","value":"auto"}\nJSON', True),
    ],
)
@pytest.mark.parametrize("is_codex", [False, True])
def test_model_setting_command_uses_host_permission(command, protected, is_codex):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    if is_codex:
        payload["turn_id"] = "codex-turn"
    result = _run(payload)
    assert result.returncode == 0 and not result.stderr
    specific = json.loads(result.stdout)["hookSpecificOutput"] if result.stdout else {}
    actual = specific.get("permissionDecision")
    assert actual == (("deny" if is_codex else "ask") if protected else None)
    if actual == "ask":
        assert "接続・課金の設定" in specific["permissionDecisionReason"]
    if protected:
        assert "atk config approval-request" in specific["permissionDecisionReason"]


@pytest.mark.parametrize(
    ("command", "protected"),
    [
        *(
            (form.replace("CHANGE", "atk config set claude_payg_weekly_budget_usd 10"), True)
            for form in (
                "if ($true) { CHANGE }",
                "foreach ($i in 1..2) {\n  Write-Host $i\n  CHANGE\n}",
                "$x = CHANGE",
                "$x = (CHANGE)",
                "& CHANGE 2>&1 | Out-Null",
            )
        ),
        ('$k="claude_code_mode"; atk config set $k x', True),
        ("atk config set $k x", True),
        ("atk config set `\n  claude_code_mode false", True),
        ('& "C:\\tools dir\\atk.cmd" config set claude_code_mode false', True),
        ('Write-Output "atk config set claude_code_mode false"', False),
        ("$t = @'\natk config set claude_code_mode false\n'@", False),
        ("if ($true) { atk config set review_models codex:sol }", False),
        ("atk config get $k", False),
    ],
)
def test_powershell_setting_change_needs_confirmation(command, protected):
    result = _run({"tool_name": "PowerShell", "tool_input": {"command": command}})
    specific = json.loads(result.stdout)["hookSpecificOutput"] if result.stdout else {}
    assert specific.get("permissionDecision") == ("ask" if protected else None)


@pytest.mark.parametrize("command", ['atk config set "$K" 10', "for k in a b; do atk config temporary set $k x; done"])
def test_unread_setting_key_explains_how_to_avoid_the_approval(command):
    result = _run({"tool_name": "Bash", "tool_input": {"command": command}}, {"AGENT_TOOLKIT_DELEGATED_SESSION": "1"})
    specific = json.loads(result.stdout)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny"
    assert "キーを直接書いて" in specific["permissionDecisionReason"]


@pytest.mark.parametrize(
    ("command", "protected"),
    [
        ("atk config set write_models agy:gemini-4-neon/medium", False),
        ("atk config temporary set review_models claude:opus/medium", False),
        ("atk config set claude_payg_weekly_budget_usd 10", True),
        ("atk config temporary clear", True),
    ],
)
def test_delegated_session_needs_approval_only_for_connection_settings(command, protected):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    result = _run(payload, {"AGENT_TOOLKIT_DELEGATED_SESSION": "1"})
    specific = json.loads(result.stdout)["hookSpecificOutput"] if result.stdout else {}
    assert specific.get("permissionDecision") == ("deny" if protected else None)
    if protected:
        assert "atk config approval-request" in specific["permissionDecisionReason"]


@pytest.mark.parametrize(("is_codex", "approve", "writes"), [(False, True, True), (False, False, False), (True, True, False)])
def test_host_decision_controls_actual_local_model_save(tmp_path, monkeypatch, capsys, is_codex, approve, writes):
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "missing"))
    setting = "false"
    payload = {
        "session_id": "permission-test",
        "tool_name": "Bash",
        "tool_input": {"command": f"atk config set claude_code_mode {setting}"},
        **({"turn_id": "codex-turn"} if is_codex else {}),
    }
    assert pretooluse.main(json.dumps(payload)) == 0
    permission = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"]
    assert permission == ("deny" if is_codex else "ask")
    if permission == "ask" and approve:
        with pytest.raises(SystemExit) as result:
            atk.main(["config", "set", "claude_code_mode", setting], home=tmp_path)
        assert result.value.code == 0
    with pytest.raises(SystemExit) as result:
        atk.main(["config", "get", "claude_code_mode"], home=tmp_path)
    assert result.value.code == 0
    assert (capsys.readouterr().out.splitlines()[-1] == setting) is writes


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize("tool_name", sorted(agent_checks.AGENTS_SERVER_HOOK_TOOL_NAMES))
def test_agents_server_pass_uses_host_output_contract(tmp_path: pathlib.Path, host: str, tool_name: str) -> None:
    """全agents_server通過の生成箇所が、ホスト別の公開hook契約へ到達する。"""
    _write_session_state(
        tmp_path,
        "host-pass",
        {
            "agents_server_cwd_by_session": {"remote": str(tmp_path)},
        },
    )
    result = _run(
        {
            "tool_name": tool_name,
            "tool_input": {"session_id": "remote", "prompt": "続行", "cwd": str(tmp_path)},
            "session_id": "host-pass",
            **({"turn_id": "codex-turn"} if host == "codex" else {}),
        },
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    output = json.loads(result.stdout) if result.stdout else {}
    assert not validate_hook_output("PreToolUse", output, host=host)
    if host == "codex":
        assert not output
    else:
        assert output["hookSpecificOutput"]["permissionDecision"] == "allow"


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize(
    "tool_input",
    [
        {"session_id": "remote", "prompt": "続行する"},
        {"session_id": "remote", "instruction": "保存開始", "extra_params": {"要求識別子": "r-1"}},
        {"session_id": "remote", "instruction": "再レビューせよ", "extra_params": {"round": "2"}},
    ],
    ids=["free-prompt", "save-start", "rereview"],
)
def test_continuation_inputs_pass_without_input_warning(tmp_path: pathlib.Path, host: str, tool_input: dict) -> None:
    _write_session_state(
        tmp_path,
        "host-continuation",
        {
            "agents_server_cwd_by_session": {"remote": str(tmp_path)},
        },
    )
    result = _run(
        {
            "tool_name": "mcp__agents_server__send_message",
            "tool_input": tool_input,
            "session_id": "host-continuation",
            **({"turn_id": "codex-turn"} if host == "codex" else {}),
        },
        env_overrides=_plan_file_state_env(tmp_path),
    )
    _assert_plain_pass(result, host)


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize(
    "operation,tool_input",
    [
        ("send_message", {"session_id": "remote"}),
        ("send_message", {"prompt": "続行"}),
        ("kill", {}),
    ],
)
def test_continuation_format_errors_pass_to_tool(tmp_path: pathlib.Path, host: str, operation: str, tool_input: dict) -> None:
    _write_session_state(
        tmp_path,
        "host-format",
        {
            "agents_server_cwd_by_session": {"remote": str(tmp_path)},
        },
    )
    result = _run(
        {
            "tool_name": f"mcp__agents_server__{operation}",
            "tool_input": tool_input,
            "session_id": "host-format",
            **({"turn_id": "codex-turn"} if host == "codex" else {}),
        },
        env_overrides=_plan_file_state_env(tmp_path),
    )
    _assert_plain_pass(result, host)


def _question_decision(tmp_path: pathlib.Path, question: dict, **payload: str) -> str:
    result = _run(
        {"tool_name": "AskUserQuestion", "session_id": "question-check", "tool_input": {"questions": [question]}, **payload},
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout or "{}")
    if output.get("decision") == "block":
        return output["reason"]
    return output.get("hookSpecificOutput", {}).get("permissionDecisionReason", "")


@pytest.mark.parametrize("codex", [False, True])
def test_recommended_question_passes_on_first_call(tmp_path: pathlib.Path, codex: bool) -> None:
    question = {
        "question": "確認区分: 認可: 作業の着手\n進めてよいですか？",
        "options": [{"label": "進める", "description": "推奨する案"}],
    }
    host = {"turn_id": "codex-turn", "tool_name": "request_user_input"} if codex else {}
    assert not _question_decision(tmp_path, question, **host)


def test_non_recommended_policy_alignment_and_async_pass(tmp_path: pathlib.Path) -> None:
    alignment = {
        "header": "認識合わせ",
        "question": "確認区分: 要件: 対象範囲\nCLIと画面が対象です。方向は合っていますか？",
        "options": [{"label": "合っている"}, {"label": "直したい点・追加の考えがある"}],
    }
    assert not _question_decision(tmp_path, alignment)
    assert not _question_decision(tmp_path, alignment, turn_id="codex-turn", tool_name="request_user_input")
    assert not _question_decision(
        tmp_path,
        {"title": "進めてよいですか？", "options": ["進める（推奨）", "直す"]},
        turn_id="codex-turn",
        tool_name="request_user_input_async",
    )


def test_question_without_subject_passes_without_blocking(tmp_path: pathlib.Path) -> None:
    reason = _question_decision(
        tmp_path,
        {"question": "このようにするつもりだが進めてよいか。ほかに要望はあるか。", "options": [{"label": "進める"}]},
    )
    assert not reason


@pytest.mark.parametrize("tool", ["AskUserQuestion", "request_user_input", "request_user_input_async"])
@pytest.mark.parametrize("old_wait", [False, True])
def test_clear_policy_correction_permits_wi_and_commit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool: str,
    old_wait: bool,
) -> None:
    monkeypatch.setattr(session_state, "state_path", lambda sid, *, state_root=None: (state_root or tmp_path) / f"{sid}.json")
    monkeypatch.setattr(hook, "_record_activity", lambda *_args, **_kwargs: None)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    session = "intake-correction"
    host = {} if tool == "AskUserQuestion" else {"turn_id": "codex-turn"}
    shell = "Bash" if not host else "exec_command"
    question = "送った方針で進めてよいですか？"
    if tool == "AskUserQuestion":
        question = f"確認区分: 要件: 適用先\n{question}"
    answer = "適用先をCLIに限定して"
    if old_wait:
        session_state.update_state(
            session, lambda state: state | {"policy_reapproval": {"owner": session, "waits": {"": None}}}
        )

    def invoke(entry: str, event: str, **payload: object) -> dict:
        data = {"cwd": str(tmp_path), "session_id": session, "hook_event_name": event, **host, **payload}
        with monkeypatch.context() as stdin, io.TextIOWrapper(io.BytesIO(json.dumps(data).encode())) as stream:
            stdin.setattr(sys, "stdin", stream)
            assert hook.main([entry]) == 0
        return json.loads(capsys.readouterr().out or "{}")

    if not old_wait:
        labels = ["合っている", "直したい点・追加の考えがある"]
        item = (
            {"title": question, "options": labels}
            if tool == "request_user_input_async"
            else {
                "header": "認識合わせ",
                "question": question,
                "options": [{"label": label} for label in labels],
                "id": "scope",
            }
        )
        asked = {"tool_name": tool, "tool_use_id": "first", "tool_input": {"questions": [item]}}
        delivery = invoke("pretooluse", "PreToolUse", **asked)
        assert delivery.get("hookSpecificOutput", {}).get("permissionDecision") != "deny", delivery
        if tool == "request_user_input_async":
            invoke("posttooluse", "PostToolUse", **asked, tool_response={})
            reply = [{"questionItemId": json.dumps([tool, "first", 0]), "answer": answer}]
            invoke(
                "user_prompt_submit",
                "UserPromptSubmit",
                prompt=f"<send_user_message_question_reply>{json.dumps(reply)}</send_user_message_question_reply>",
            )
        else:
            answers = {"scope": {"answers": [answer]}} if host else {question: answer}
            invoke("posttooluse", "PostToolUse", **asked, tool_response={"answers": answers})

    for command in ("atk wi add --body-file=draft.md", "git commit -m test"):
        output = invoke("pretooluse", "PreToolUse", tool_name=shell, tool_input={"command": command})
        assert output.get("decision") != "block", output
        assert output.get("hookSpecificOutput", {}).get("permissionDecision") != "deny", output


@pytest.mark.parametrize("tool", ["AskUserQuestion", "ExitPlanMode", "mcp__agents_server__send_to_user"])
@pytest.mark.parametrize(
    "text",
    [
        "発話の理解: 原文: 対象を確認した。",
        "既存の基準で足りるため規範は足さない。",
        "形式検証の判定という見出しはないが、保証範囲と費用を比較した。",
    ],
)
def test_quality_wording_passes_without_first_rejection(tool: str, text: str, capsys: pytest.CaptureFixture[str]) -> None:
    inputs = (
        {"questions": [{"question": f"確認区分: 選好: 対象範囲\n{text}"}]}
        if tool == "AskUserQuestion"
        else {"plan" if tool == "ExitPlanMode" else "message": text}
    )
    payload = {"session_id": "quality-wording", "turn_id": "turn", "tool_name": tool, "tool_input": inputs}
    assert pretooluse.main(json.dumps(payload)) == 0
    output = capsys.readouterr().out
    result = json.loads(output) if output else {}
    assert result.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"
