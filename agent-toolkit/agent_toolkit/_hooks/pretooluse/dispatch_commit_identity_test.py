# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
# pylint: disable=protected-access
"""dispatch_commit_identityの契約テスト。"""

import json
import pathlib

import pytest

from agent_toolkit._hooks.pretooluse import commit_identity
from agent_toolkit._hooks.pretooluse import dispatch as pretooluse
from agent_toolkit._testing.dispatch_support import _denial_reason, _write_claude_transcript
from agent_toolkit._testing.dispatch_support import _existing_work_contract as _existing_work_contract


def test_codex_without_git_hook_checks_commit_attribution(capsys: pytest.CaptureFixture[str]) -> None:
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "git commit -m '変更'"},
        "turn_id": "codex-turn",
        "model": "gpt-6.1-sol",
        "reasoning_effort": "medium",
    }

    assert pretooluse.main(json.dumps(payload)) == 0
    assert "Co-Authored-By: GPT-6.1 Sol / Medium <noreply@openai.com>" in _denial_reason(capsys.readouterr())


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("git commit -m '変更'", None),
        ("git commit -m '変更' -m 'Co-Authored-By: Incorrect <other@example.com>'", None),
        ("git commit -m '変更' -m '20261126-123456-001.md'", "20261126-123456-001.md"),
        ("git commit -m '変更\n本文'", "空行"),
        ("git commit --no-verify -m '変更'", "GPT-6.1 Sol / Medium"),
    ],
)
def test_attribution_is_deferred_only_when_git_hook_can_correct_it(
    command: str, reason: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commit_identity, "commit_hook_installed", lambda **_: True)
    monkeypatch.setattr(commit_identity, "static_commit_body_safe", lambda *_: True)
    payload = {
        "tool_name": "Bash",
        "turn_id": "codex-turn",
        "model": "gpt-6.1-sol",
        "reasoning_effort": "medium",
    }
    decision = pretooluse._decide_bash_tool(payload, {"command": command}, "test-commit", is_codex=True)
    if reason is None:
        assert decision.block is None
    else:
        assert decision.block is not None and reason in decision.block


@pytest.mark.parametrize("extra_payload", [{}, {"turn_id": "codex-turn"}], ids=["claude", "codex"])
@pytest.mark.parametrize(
    "command, code",
    [
        ("git status", 0),
        ("printf '%s' 'git commit -m example'", 0),
        ("git commit --amend --no-edit", 0),
        ("git commit --fixup HEAD", 0),
        ("git commit --squash=HEAD", 0),
        ("git commit -F missing.txt", 0),
    ],
)
def test_bash_without_commit_message_does_not_acquire_attribution_inputs(
    command: str, code: int, extra_payload: dict[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """対象本文が無ければ、帰属固有のidentity・記録・設定の取得へ進まない。

    書式不正の本文は、全違反を1回の遮断へ並べるため帰属の検査も受ける。
    """

    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("帰属の対象が無いBashで依存情報を取得した")

    monkeypatch.setattr(commit_identity, "hook_observed_identity", unexpected)
    monkeypatch.setattr(commit_identity, "claude_commit_attribution_disabled", unexpected)
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "isSidechain": True, **extra_payload}
    assert pretooluse.main(json.dumps(payload)) == 0
    captured = capsys.readouterr()
    assert ("空行" in _denial_reason(captured)) == (code == 2)


@pytest.mark.parametrize("extra_payload", [{}, {"turn_id": "codex-turn"}], ids=["claude", "codex"])
@pytest.mark.parametrize("option", ["-F", "--file", "--file="])
@pytest.mark.parametrize("case", ["valid", "format", "attribution"])
def test_commit_message_file_checks_format_and_attribution(
    tmp_path: pathlib.Path,
    option: str,
    extra_payload: dict[str, str],
    case: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    message = tmp_path / "message.txt"
    author = (
        "GPT-6.1 Sol / Medium <noreply@openai.com>" if extra_payload else "Claude Opus 5.5 / Medium <noreply@anthropic.com>"
    )
    trailer = author if case != "attribution" else "別モデル <other@example.com>"
    separator_line = "\n" if case == "format" else "\n\n"
    message.write_text(f"fix: 変更{separator_line}Co-Authored-By: {trailer}\n", encoding="utf-8")
    separator = "" if option.endswith("=") else " "
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": f"git commit {option}{separator}message.txt"},
        "cwd": str(tmp_path),
        "model": "gpt-6.1-sol" if extra_payload else "claude-opus-5-5",
        "effort": {"level": "medium"},
        "isSidechain": True,
        **extra_payload,
    }
    assert pretooluse.main(json.dumps(payload)) == 0
    reason = _denial_reason(capsys.readouterr())
    if case == "valid":
        assert not reason
    elif case == "format":
        assert "空行" in reason
    else:
        assert author in reason


@pytest.mark.parametrize("reader", ["cat --", "sed -n '1,200p'", "sed -n '1,200p' --", "awk '{print}'"])
def test_commit_rules_read_delivers_observed_trailer_and_allows_same_turn_commit(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    reader: str,
) -> None:
    rules = tmp_path / "different root" / "skills/atk-mode/references/commit-message.md"
    rules.parent.mkdir(parents=True)
    rules.write_text("帰属規範\n", encoding="utf-8")
    payload = {
        "tool_name": "Bash",
        "turn_id": "codex-turn",
        "model": "gpt-6.1-sol",
        "reasoning_effort": "medium",
        "cwd": str(tmp_path),
        "tool_input": {"command": f"{reader} '{rules}'"},
    }
    assert pretooluse.main(json.dumps(payload)) == 0
    captured = capsys.readouterr()
    notice = json.loads(captured.out)["hookSpecificOutput"]["additionalContext"]
    trailer = "Co-Authored-By: GPT-6.1 Sol / Medium <noreply@openai.com>"
    assert trailer in notice and "読取時点" in notice
    assert not captured.err
    payload["tool_input"] = {"command": f"git commit -m 'fix: 変更' -m '{trailer}'"}
    assert pretooluse.main(json.dumps(payload)) == 0
    assert not _denial_reason(capsys.readouterr())
    payload["reasoning_effort"] = "high"
    assert pretooluse.main(json.dumps(payload)) == 0
    assert "GPT-6.1 Sol / High" in _denial_reason(capsys.readouterr())
    for value in ("誤った行", f"{trailer}\n{trailer}"):
        payload["tool_input"] = {"command": f"git commit -m 'fix: 変更' -m '{value}'"}
        assert pretooluse.main(json.dumps(payload)) == 0
        assert "GPT-6.1 Sol / High" in _denial_reason(capsys.readouterr())


@pytest.mark.parametrize("case", ["literal", "search", "other", "missing", "unknown", "retired", "claude-unknown"])
def test_commit_rules_read_notice_is_limited_to_observed_reads(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    rules = tmp_path / "skills/atk-mode/references/commit-message.md"
    rules.parent.mkdir(parents=True)
    rules.write_text("帰属規範\n", encoding="utf-8")
    other = rules.with_name("other.md")
    other.write_text("別資料\n", encoding="utf-8")
    commands = {
        "literal": f"printf '%s' '{rules}'",
        "search": f"rg -F -- '帰属' '{rules}'",
        "other": f"cat '{other}'",
        "missing": f"cat '{tmp_path}/missing/skills/atk-mode/references/commit-message.md'",
    }
    retired = tmp_path / "skills/commit/references/message.md"
    retired.parent.mkdir(parents=True)
    retired.write_text("帰属規範\n", encoding="utf-8")
    commands["retired"] = f"cat '{retired}'"
    payload = {
        "tool_name": "Bash",
        "turn_id": "codex-turn",
        "model": "gpt-6.1-sol",
        "reasoning_effort": "medium",
        "cwd": str(tmp_path),
        "tool_input": {"command": commands.get(case, f"cat '{rules}'")},
    }
    if case == "unknown":
        payload.pop("model")
        payload.pop("reasoning_effort")
    if case == "claude-unknown":
        for key in ("turn_id", "model", "reasoning_effort"):
            payload.pop(key)
        payload["tool_name"] = "Read"
        payload["tool_input"] = {"file_path": str(rules)}
    assert pretooluse.main(json.dumps(payload)) == 0
    assert "読取時点" not in capsys.readouterr().out


@pytest.mark.parametrize("tool", ["Read", "Bash"])
@pytest.mark.parametrize("disabled", [False, True])
def test_claude_commit_rules_read_delivers_observed_trailer(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool: str,
    *,
    disabled: bool,
) -> None:
    """Claude Codeでも帰属資料の読取（`Read`と静的な読取コマンド）の時点に、検査が期待する帰属行を示す。

    帰属行を空文字で無効にした設定では、検査も帰属行を求めないため示さない。
    """
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    rules = tmp_path / "plugin" / "skills/atk-mode/references/commit-message.md"
    rules.parent.mkdir(parents=True)
    rules.write_text("帰属規範\n", encoding="utf-8")
    if disabled:
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude/settings.json").write_text('{"attribution":{"commit":""}}', encoding="utf-8")
    transcript = _write_claude_transcript(tmp_path / "project-records" / "session-1.jsonl", ["claude-opus-5-5"])
    payload = {
        "tool_name": tool,
        "tool_input": {"file_path": str(rules)} if tool == "Read" else {"command": f"cat -- '{rules}'"},
        "cwd": str(tmp_path),
        "transcript_path": str(transcript),
        "effort": {"level": "low"},
    }
    assert pretooluse.main(json.dumps(payload)) == 0
    output = capsys.readouterr().out
    trailer = "Co-Authored-By: Claude Opus 5.5 / Low <noreply@anthropic.com>"
    assert (trailer in output) is not disabled
    if not disabled:
        assert "「`Co-Authored-By:`」" in json.loads(output)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("host", ["claude-unknown", "claude-disabled", "codex-unknown", "codex-observed"])
@pytest.mark.parametrize("source", ["message", "heredoc", "file"])
def test_commit_format_blocks_independently_of_attribution(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], host: str, source: str
) -> None:
    (tmp_path / "message.txt").write_text("件名\n本文\n", encoding="utf-8")
    commands = {
        "message": "git commit -m '件名\n本文'",
        "heredoc": "git commit -F - <<'EOF'\n件名\n本文\nEOF",
        "file": "git commit -F message.txt",
    }
    payload = {
        "session_id": "format-case",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": commands[source]},
    }
    if host.startswith("codex"):
        payload["turn_id"] = "codex-turn"
    if host == "codex-observed":
        payload.update(model="gpt-6.1-sol", reasoning_effort="medium")
    if host == "claude-disabled":
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude/settings.json").write_text('{"attribution":{"commit":""}}', encoding="utf-8")
    assert pretooluse.main(json.dumps(payload)) == 0
    error = _denial_reason(capsys.readouterr())
    assert "空行" in error and "再実行" in error


def test_claude_commit_uses_observed_identity_from_transcript(
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """Claude Codeの通常commitはtranscript中の最後の観測identityへ接続する。"""
    transcript = _write_claude_transcript(tmp_path / "transcript.jsonl", ["claude-opus-5-5"])
    trailer = "Co-Authored-By: Claude Opus 5.5 / Medium <noreply@anthropic.com>"
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": f"git commit -m '変更' -m '{trailer}'"},
        "transcript_path": str(transcript),
    }

    assert pretooluse.main(json.dumps(payload)) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
