"""モデル・接続設定の承認のUWIを出し、回答と中身が一致する変更だけをhookが通すことを検証する。  pyfltr: allow-comment"""

import io
import json
import pathlib
import re
from typing import Any

import pytest

from agent_toolkit._atk import config_approvals
from agent_toolkit._atk.wi import entries, frontmatter, sync, uwi, uwi_body
from agent_toolkit._common import delegated_session, usage_settings
from agent_toolkit._hooks.pretooluse import dispatch as pretooluse
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main

__all__ = ["_isolate_platformdirs"]

_VALUE = "codex:sol/high,claude:sonnet/medium"
_UNTIL = "2099-01-01T12:00:00+09:00"
_ARGUMENTS = ("temporary", "set", "review_model", _VALUE, "--until", _UNTIL)


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="fixture")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(sync, "DEFAULT_STORAGE", sync.Storage(local_only=True))
    monkeypatch.delenv(delegated_session.DELEGATED_SESSION_ENV, raising=False)
    monkeypatch.delenv(delegated_session.OWNER_SESSION_ENV, raising=False)
    return notes


def _request(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], *arguments: str, scope: str = "once") -> str:
    work = git_repository.init_repository(tmp_path / "work", origin="https://github.com/example/repo.git")
    capsys.readouterr()
    assert (
        _main(
            tmp_path,
            "config",
            config_approvals.SUBCOMMAND,
            "--reason",
            "実行レビューの候補にSonnetを足す",
            "--scope",
            scope,
            "--target-repo",
            str(work),
            "--",
            *arguments,
        )
        == 0
    )
    captured = capsys.readouterr()
    saved = re.search(r"承認のUWIを保存した: (\S+)", captured.out + captured.err)
    assert saved is not None
    return saved.group(1)


def _answer(notes: pathlib.Path, filename: str, answer: str) -> None:
    assert uwi.answer_uwi(notes, filename=filename, answer=answer, storage=sync.DEFAULT_STORAGE)


def _decide(capsys: pytest.CaptureFixture[str], command: str, *, codex: bool = False, attempt: str = "1") -> dict[str, Any]:
    capsys.readouterr()
    payload = {
        "session_id": "orchestrator",
        "tool_use_id": f"use-{attempt}",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        **({"turn_id": "codex-turn"} if codex else {}),
    }
    assert pretooluse.main(json.dumps(payload)) == 0
    output = capsys.readouterr().out
    return json.loads(output).get("hookSpecificOutput", {}) if output else {}


def _command(*arguments: str) -> str:
    return config_approvals.command_text(arguments)


@pytest.mark.parametrize("codex", [False, True], ids=["delegated-claude", "codex"])
def test_approved_change_runs_without_confirmation_once(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    codex: bool,
) -> None:
    if not codex:
        monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    filename = _request(tmp_path, capsys, *_ARGUMENTS)
    command = _command(*_ARGUMENTS)
    assert _decide(capsys, command, codex=codex).get("permissionDecision") == "deny"
    _answer(notes, filename, config_approvals.ALLOW_CHOICE)

    decision = _decide(capsys, command, codex=codex)

    assert decision.get("permissionDecision") == (None if codex else "allow")
    assert _main(tmp_path, "config", *_ARGUMENTS) == 0
    assert usage_settings.read_settings() == {"values": {"review_model": _VALUE}, "until": _UNTIL}
    again = _decide(capsys, command, codex=codex, attempt="2")
    assert again.get("permissionDecision") == "deny"
    assert config_approvals.SUBCOMMAND in again["permissionDecisionReason"]
    saved = frontmatter.parse_frontmatter(entries.entry_path(notes, filename).read_text(encoding="utf-8"))
    assert saved is not None and saved[0]["operation_approval"]["state"] == "consumed"


@pytest.mark.parametrize(
    "arguments",
    [
        ("temporary", "set", "review_model", "claude:sonnet/medium,codex:sol/high", "--until", _UNTIL),
        ("temporary", "set", "review_model", _VALUE, "--until", "2099-01-02T12:00:00+09:00"),
        ("temporary", "set", "review_model", _VALUE),
        ("temporary", "set", "execute_model", _VALUE, "--until", _UNTIL),
        ("set", "review_model", _VALUE),
    ],
    ids=["order", "until", "no-until", "key", "subcommand"],
)
def test_change_different_from_approval_is_denied(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: tuple[str, ...],
) -> None:
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    filename = _request(tmp_path, capsys, *_ARGUMENTS)
    _answer(notes, filename, config_approvals.ALLOW_CHOICE)

    decision = _decide(capsys, _command(*arguments))

    assert decision.get("permissionDecision") == "deny"
    assert config_approvals.NEXT_ACTION in decision["permissionDecisionReason"]
    assert _decide(capsys, _command(*_ARGUMENTS), attempt="2").get("permissionDecision") == "allow"


@pytest.mark.parametrize("answers", [(), ("許可しない",), ("許可する", "許可しない")], ids=["unanswered", "denied", "revoked"])
def test_unapproved_request_is_denied(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answers: tuple[str, ...],
) -> None:
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    filename = _request(tmp_path, capsys, *_ARGUMENTS)
    for answer in answers:
        _answer(notes, filename, answer)

    assert _decide(capsys, _command(*_ARGUMENTS)).get("permissionDecision") == "deny"


def test_count_scope_allows_the_approved_number_of_runs(
    tmp_path: pathlib.Path, notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    arguments = ("engine-order", "claude-primary")
    filename = _request(tmp_path, capsys, *arguments, scope="count:2")
    _answer(notes, filename, config_approvals.ALLOW_CHOICE)

    results = [_decide(capsys, _command(*arguments), attempt=str(index)).get("permissionDecision") for index in range(3)]

    assert results == ["allow", "allow", "deny"]


def test_interactive_claude_code_still_asks_without_approval(
    tmp_path: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    decision = _decide(capsys, _command(*_ARGUMENTS))

    assert decision.get("permissionDecision") == "ask"
    assert config_approvals.SUBCOMMAND in decision["permissionDecisionReason"]


def test_config_update_approval_matches_operation(
    tmp_path: pathlib.Path, notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    operation = {"action": "set", "key": "review_model", "value": _VALUE}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(operation)))
    filename = _request(tmp_path, capsys, "update")
    _answer(notes, filename, config_approvals.ALLOW_CHOICE)
    other = {**operation, "value": "claude:sonnet/medium"}

    assert _decide(capsys, f"atk config update <<'JSON'\n{json.dumps(other)}\nJSON").get("permissionDecision") == "deny"
    approved = f"atk config update <<'JSON'\n{json.dumps(operation, indent=1)}\nJSON"
    assert _decide(capsys, approved, attempt="2").get("permissionDecision") == "allow"


def test_two_requests_share_the_fixed_form(tmp_path: pathlib.Path, notes: pathlib.Path) -> None:
    def form(arguments: tuple[str, ...], reason: str) -> tuple[list[str], list[str]]:
        tool_input = config_approvals.normalize(arguments)
        assert tool_input is not None
        request = config_approvals.build_request(tool_input)
        message = config_approvals.render_message(request, command=_command(*arguments), reason=reason)
        parsed = frontmatter.parse_frontmatter(message)
        assert parsed is not None
        shape: list[str] = []
        fenced = False
        for line in parsed[1].splitlines():
            if line.startswith("```"):
                fenced = not fenced
                shape.append(line)
                continue
            if fenced or line.startswith("| `"):
                line = "<値>"
            elif line.startswith(("# ", "期限: ")):
                line = line.split(": ", 1)[0] + ": <値>"
            elif line == reason:
                line = "<理由>"
            if not shape or shape[-1] != line or line != "<値>":
                shape.append(line)
        return shape, json.loads(parsed[0]["permission_request"])["allow_choice"]

    first = form(_ARGUMENTS, "実行レビューの候補にSonnetを足す")
    second = form(("engine-order", "claude-primary"), "Codexの週次枠を温存する")

    assert first == second
    assert _main(tmp_path, "config", config_approvals.SUBCOMMAND, "--reason", "x", "--", "show") == 2


@pytest.mark.parametrize(
    "suffix",
    [" && echo hi", "; rm -rf build", " | tee copied.txt", " > saved.txt"],
    ids=["and", "sequence", "pipe", "redirect"],
)
def test_approval_does_not_cover_chained_commands(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    suffix: str,
) -> None:
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    filename = _request(tmp_path, capsys, *_ARGUMENTS)
    _answer(notes, filename, config_approvals.ALLOW_CHOICE)

    assert _decide(capsys, _command(*_ARGUMENTS) + suffix).get("permissionDecision") == "deny"
    assert _decide(capsys, "FOO=1 " + _command(*_ARGUMENTS), attempt="2").get("permissionDecision") == "deny"
    assert _decide(capsys, _command(*_ARGUMENTS), attempt="3").get("permissionDecision") == "allow"


@pytest.mark.parametrize("arguments", [_ARGUMENTS, ("engine-order", "claude-primary")], ids=["temporary", "engine-order"])
def test_fixed_form_opens_with_a_question(arguments: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> None:
    tool_input = config_approvals.normalize(arguments)
    assert tool_input is not None
    message = config_approvals.render_message(
        config_approvals.build_request(tool_input), command=_command(*arguments), reason="理由"
    )
    parsed = frontmatter.parse_frontmatter(message)
    assert parsed is not None

    uwi_body.warn_question_quality("x.md", parsed[1], "choice")

    assert "問い（疑問文）が無い" not in capsys.readouterr().err


@pytest.mark.parametrize("key", ["codex_subscription_permitted", "claude_credits_permitted"])
def test_usage_permission_needs_approval(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], key: str
) -> None:
    del notes
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    command = _command("set", key, "true", "--account", "current")
    assert _decide(capsys, command).get("permissionDecision") == "deny"
