"""接続・課金の設定の承認のUWIを出し、回答と中身が一致する変更だけをhookが通すことを検証する。  pyfltr: allow-comment"""

import datetime
import io
import json
import pathlib
import re
import time
from typing import Any

import pytest

from agent_toolkit._atk import config_approvals
from agent_toolkit._atk.wi import entries, frontmatter, sync, uwi, uwi_body, uwi_thread
from agent_toolkit._common import delegated_session, usage_observation, usage_settings
from agent_toolkit._hooks.pretooluse import dispatch as pretooluse
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main

__all__ = ["_isolate_platformdirs"]

_VALUE = "30"
_UNTIL = "2099-01-01T12:00:00+09:00"
_KEY = "codex_payg_weekly_budget_usd"
_ARGUMENTS = ("temporary", "set", _KEY, _VALUE, "--until", _UNTIL)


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
    assert usage_settings.read_settings() == {"values": {_KEY: _VALUE}, "until": _UNTIL}
    again = _decide(capsys, command, codex=codex, attempt="2")
    assert again.get("permissionDecision") == "deny"
    assert config_approvals.SUBCOMMAND in again["permissionDecisionReason"]
    saved = frontmatter.parse_frontmatter(entries.entry_path(notes, filename).read_text(encoding="utf-8"))
    assert saved is not None and saved[0]["operation_approval"]["state"] == "consumed"


@pytest.mark.parametrize(
    "arguments",
    [
        ("temporary", "set", _KEY, "31", "--until", _UNTIL),
        ("temporary", "set", _KEY, _VALUE, "--until", "2099-01-02T12:00:00+09:00"),
        ("temporary", "set", _KEY, _VALUE),
        ("temporary", "set", "claude_payg_weekly_budget_usd", _VALUE, "--until", _UNTIL),
        ("set", _KEY, _VALUE),
    ],
    ids=["value", "until", "no-until", "key", "subcommand"],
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
    arguments = ("set", "claude_code_mode", "false")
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
    operation = {"action": "set", "key": "claude_code_mode", "value": "false"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(operation)))
    filename = _request(tmp_path, capsys, "update")
    _answer(notes, filename, config_approvals.ALLOW_CHOICE)
    other = {**operation, "value": "true"}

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
            elif line.startswith(uwi_thread.POST_MARKER_PREFIX):
                # 投稿の標識は時刻・IDと問いのコマンドだけが要求ごとに変わる。  # pyfltr: allow-comment
                post = json.loads(line.removeprefix(uwi_thread.POST_MARKER_PREFIX).removesuffix(" -->"))
                post.update(id="<値>", at="<値>", question=re.sub(r"`[^`]*`", "`<値>`", post["question"]))
                line = json.dumps(post, ensure_ascii=False)
            elif line.startswith("# "):
                line = re.sub(r"`[^`]*`", "`<値>`", line)
            elif line.startswith("期限: "):
                line = line.split(": ", 1)[0] + ": <値>"
            elif line == f"理由: {reason}":
                line = "理由: <理由>"
            if not shape or shape[-1] != line or line != "<値>":
                shape.append(line)
        return shape, json.loads(parsed[0]["permission_request"])["allow_choice"]

    first = form(_ARGUMENTS, "締切前の修正に従量課金を使う")
    second = form(("set", "claude_code_mode", "false"), "Code Modeを止めて挙動を比べる")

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


@pytest.mark.parametrize("arguments", [_ARGUMENTS, ("set", "claude_code_mode", "false")], ids=["temporary", "set"])
def test_fixed_form_opens_with_a_question(arguments: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> None:
    tool_input = config_approvals.normalize(arguments)
    assert tool_input is not None
    message = config_approvals.render_message(
        config_approvals.build_request(tool_input), command=_command(*arguments), reason="理由"
    )
    parsed = frontmatter.parse_frontmatter(message)
    assert parsed is not None

    uwi_body.warn_question_quality("x.md", parsed[1])

    assert "疑問文になっていない" not in capsys.readouterr().err


_RESERVE = "claude_weekly_reserve"
_RESERVE_CLEAR = ("temporary", "clear", _RESERVE)


def _observe_weekly_reset(*, observed: bool = True, remaining: int = 3 * 86400) -> float:
    reset = float(int(time.time()) + remaining)
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    if observed:
        usage_observation.observe(
            [
                usage_observation.QuotaWindow(
                    engine="claude",
                    account="one",
                    contract="max",
                    window_id="weekly_all",
                    used_percent=80.0,
                    resets_at=reset,
                    observed_at=time.time(),
                    scope="all",
                )
            ],
        )
    return reset


def _release(deadline: float) -> tuple[str, ...]:
    until = datetime.datetime.fromtimestamp(deadline, datetime.UTC).isoformat()
    return ("temporary", "set", _RESERVE, "off", "--until", until)


@pytest.fixture(name="role", params=["interactive", "delegated-claude", "codex"])
def _role(request: pytest.FixtureRequest, notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "delegated-claude":
        monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    return request.param


def test_pace_release_until_reset_and_return_need_no_approval(role: str, capsys: pytest.CaptureFixture[str]) -> None:
    reset = _observe_weekly_reset()
    for arguments in (
        _release(reset),
        _release(reset + 1),
        _release(reset - 3600),
        _RESERVE_CLEAR,
        (*_RESERVE_CLEAR, "--json"),
    ):
        for redirect in ("", " 2>&1", " 2>/dev/null", " > out.json", " >out.json 2>&1"):
            command = _command(*arguments) + redirect
            assert "permissionDecision" not in _decide(capsys, command, codex=role == "codex"), command


def test_other_temporary_changes_stay_protected(role: str, capsys: pytest.CaptureFixture[str]) -> None:
    reset = _observe_weekly_reset()
    expected = "ask" if role == "interactive" else "deny"
    until = _release(reset)[-1]
    for command in (
        _command(*_release(reset + 86400)),
        f"atk config temporary set {_RESERVE} off",
        f'atk config temporary set {_RESERVE} off --until "$UNTIL"',
        f"atk config temporary set {_RESERVE} on --until {until}",
        f"atk config temporary set {_KEY} {_VALUE} --until {until}",
        f"atk config temporary clear {_KEY}",
        "atk config temporary clear",
        f"atk config temporary clear {_RESERVE} && atk config temporary clear",
        "atk config set claude_payg_weekly_budget_usd 10",
        "atk config set account_settings '{}'",
    ):
        for redirect in ("", " 2>&1", " > out.json"):
            decision = _decide(capsys, command + redirect, codex=role == "codex")
            assert decision.get("permissionDecision") == expected, command + redirect


def test_release_past_the_reset_shows_the_command_without_approval(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    reset = _observe_weekly_reset(observed=False)
    decision = _decide(capsys, _command(*_release(reset)))
    assert decision["permissionDecision"] == "deny"
    assert "atk config usage --refresh" in decision["permissionDecisionReason"]
    passed = _observe_weekly_reset(remaining=-60)
    reason = _decide(capsys, _command(*_release(passed + 7 * 86400)), attempt="passed")["permissionDecisionReason"]
    assert "atk config usage --refresh" in reason and "off --until" not in reason
    reset = _observe_weekly_reset()
    reason = _decide(capsys, _command(*_release(reset + 86400)), attempt="2")["permissionDecisionReason"]
    suggested = re.search(r"`(atk config temporary set claude_weekly_reserve off --until [^`]+)`", reason)
    assert suggested is not None
    assert "permissionDecision" not in _decide(capsys, suggested[1], attempt="3")


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        (("set", _KEY, "abc"), "0以上の数値"),
        (("set", _KEY), "設定する値"),
        (("set", _KEY, "5", "--account", "current"), "アカウントごとに値を持てないキー"),
        (("set", _KEY, "5", "--clear"), "`--clear`では値を指定しない"),
        (("set", "account_settings", "--clear"), "全ての行を消す"),
        (("temporary", "set", _KEY, "abc"), "0以上の数値"),
        (("temporary", "set", _KEY, _VALUE, "--until", "2020-01-01T12:00:00+09:00"), "期限が過ぎている"),
    ],
)
def test_change_rejected_on_execution_is_not_asked_to_the_user(tmp_path, notes, capsys, arguments, reason) -> None:
    before = git_repository.git_output(notes, "rev-parse", "HEAD")
    assert _main(tmp_path, "config", config_approvals.SUBCOMMAND, "--reason", "理由", "--", *arguments) == 2
    asked = capsys.readouterr().err
    assert reason in asked
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == before
    assert _main(tmp_path, "config", *arguments) == 2
    assert capsys.readouterr().err == asked


@pytest.mark.parametrize(
    ("operation", "reason"),
    [
        ({"action": "temporary-remove"}, "keyは文字列で指定してください"),
        ({"action": "foo"}, "設定の操作が不正です"),
        ({"action": "set", "key": _KEY, "value": 3}, "valueは文字列で指定してください"),
        ({"action": "clear", "key": "account_settings"}, "全ての行を消す"),
        ([], "JSONオブジェクトを指定してください"),
    ],
)
def test_update_rejected_on_execution_is_not_asked_to_the_user(tmp_path, monkeypatch, capsys, operation, reason) -> None:
    errors = []
    for arguments in ((config_approvals.SUBCOMMAND, "--dry-run", "--reason", "理由", "--", "update"), ("update",)):
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(operation).encode())))
        assert _main(tmp_path, "config", *arguments) == 2
        output = capsys.readouterr()
        assert not output.out
        errors.append(output.err)
    assert reason in errors[0]
    assert errors[0] == errors[1]


@pytest.mark.parametrize(
    ("arguments", "operation"),
    [
        (("set", _KEY, _VALUE), None),
        (("set", _KEY, "--clear"), None),
        (_ARGUMENTS, None),
        (("temporary", "clear", _KEY), None),
        (("temporary", "clear"), None),
        (("update",), {"action": "set", "key": _KEY, "value": _VALUE}),
        (("update",), {"action": "clear", "key": _KEY}),
        (("update",), {"action": "temporary-remove", "key": _KEY}),
    ],
)
def test_valid_change_is_asked_to_the_user(tmp_path, monkeypatch, capsys, arguments, operation) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(operation)))
    assert _main(tmp_path, "config", config_approvals.SUBCOMMAND, "--dry-run", "--reason", "理由", "--", *arguments) == 0
    assert config_approvals.command_text(arguments, operation) in capsys.readouterr().out
