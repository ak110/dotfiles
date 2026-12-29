import datetime
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any, Literal

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config_approvals, config_resolution, config_stage_models, config_usage
from agent_toolkit._atk.environment import AGENT_ENVIRONMENT_VARIABLES
from agent_toolkit._atk.wi import entries, frontmatter, sync, uwi, uwi_body, uwi_thread
from agent_toolkit._common import config_confirmations, delegated_session, payg_spending, usage_observation, usage_settings
from agent_toolkit._hooks import posttooluse
from agent_toolkit._hooks.pretooluse import dispatch as pretooluse
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main, _write_config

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
    for name in (*AGENT_ENVIRONMENT_VARIABLES, *delegated_session.CURRENT_CONVERSATION_ENVS):
        monkeypatch.delenv(name, raising=False)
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


def _approve(monkeypatch: pytest.MonkeyPatch, decision: dict[str, Any]) -> None:
    assert decision["permissionDecision"] == "ask"
    name, value = decision["updatedInput"]["command"].splitlines()[0].removeprefix("export ").split("=")
    monkeypatch.setenv(name, value.strip("'"))


type _Host = Literal["claude", "delegated-claude", "codex", "antigravity"]
_HOST_ENVIRONMENTS: dict[_Host, dict[str, str]] = {
    "claude": {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "orchestrator"},
    "delegated-claude": {
        "CLAUDECODE": "1",
        "CLAUDE_CODE_SESSION_ID": "orchestrator",
        delegated_session.DELEGATED_SESSION_ENV: "1",
    },
    "codex": {"CODEX_THREAD_ID": "orchestrator"},
    "antigravity": {"ANTIGRAVITY_CONVERSATION_ID": "orchestrator"},
}


@pytest.fixture(name="agent")
def _agent(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[_Host], None]:
    del notes

    def enter(host: _Host) -> None:
        for name, value in _HOST_ENVIRONMENTS[host].items():
            monkeypatch.setenv(name, value)

    return enter


def _run_update(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, operation: object) -> int:
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(operation).encode())))
    return _main(tmp_path, "config", "update")


@pytest.mark.parametrize("host", _HOST_ENVIRONMENTS)
def test_approved_change_is_saved_once(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    agent: Callable[[_Host], None],
    capsys: pytest.CaptureFixture[str],
    host: _Host,
) -> None:
    filename = _request(tmp_path, capsys, *_ARGUMENTS)
    agent(host)
    assert _main(tmp_path, "config", *_ARGUMENTS) == 2
    refused = capsys.readouterr().err
    assert config_approvals.SUBCOMMAND in refused and "何も保存していません" in refused
    assert not usage_settings.read_settings().get("values")
    _answer(notes, filename, config_approvals.ALLOW_CHOICE)
    if host.endswith("claude"):
        decision = _decide(capsys, _command(*_ARGUMENTS))
        assert decision["permissionDecision"] == "allow"
        assert '<atk-auto source="pretooluse" kind="notice">' in decision["additionalContext"]
        for chained in (" && echo hi", " > saved.txt"):
            assert "permissionDecision" not in _decide(capsys, _command(*_ARGUMENTS) + chained)

    assert _main(tmp_path, "config", *_ARGUMENTS) == 0
    assert usage_settings.read_settings() == {"values": {_KEY: _VALUE}, "until": _UNTIL}
    assert _main(tmp_path, "config", *_ARGUMENTS) == 2
    saved = frontmatter.parse_frontmatter(entries.entry_path(notes, filename).read_text(encoding="utf-8"))
    assert saved is not None and saved[0]["operation_approval"]["state"] == "consumed"
    assert "operation_approval_last_use" not in saved[0]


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
def test_change_different_from_approval_is_refused(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    agent: Callable[[_Host], None],
    capsys: pytest.CaptureFixture[str],
    arguments: tuple[str, ...],
) -> None:
    filename = _request(tmp_path, capsys, *_ARGUMENTS)
    _answer(notes, filename, config_approvals.ALLOW_CHOICE)
    agent("claude")
    assert _decide(capsys, _command(*_ARGUMENTS)).get("permissionDecision") == "allow"

    assert _main(tmp_path, "config", *arguments) == 2
    assert _main(tmp_path, "config", *_ARGUMENTS) == 0


@pytest.mark.parametrize("answers", [(), ("許可しない",), ("許可する", "許可しない")], ids=["unanswered", "denied", "revoked"])
def test_unapproved_request_is_refused(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    agent: Callable[[_Host], None],
    capsys: pytest.CaptureFixture[str],
    answers: tuple[str, ...],
) -> None:
    filename = _request(tmp_path, capsys, *_ARGUMENTS)
    for answer in answers:
        _answer(notes, filename, answer)
    agent("delegated-claude")

    assert _main(tmp_path, "config", *_ARGUMENTS) == 2


def test_count_scope_allows_the_approved_number_of_runs(
    tmp_path: pathlib.Path, notes: pathlib.Path, agent: Callable[[_Host], None], capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = ("set", "claude_code_mode", "false")
    filename = _request(tmp_path, capsys, *arguments, scope="count:2")
    _answer(notes, filename, config_approvals.ALLOW_CHOICE)
    agent("delegated-claude")

    assert [_main(tmp_path, "config", *arguments) for _ in range(3)] == [0, 0, 2]


def test_rejected_value_does_not_use_up_the_confirmation(
    tmp_path: pathlib.Path, agent: Callable[[_Host], None], capsys: pytest.CaptureFixture[str]
) -> None:
    agent("claude")
    assert _decide(capsys, _command("set", _KEY, "abc"))["permissionDecision"] == "ask"
    assert _main(tmp_path, "config", "set", _KEY, "abc") == 2
    assert "0以上の数値" in capsys.readouterr().err


@pytest.mark.parametrize("update", [False, True])
def test_setting_question_distinguishes_saved_and_temporary_removal(
    agent: Callable[[_Host], None], capsys: pytest.CaptureFixture[str], *, update: bool
) -> None:
    def question(command: str, action: str, key: str, **fields: str) -> str:
        if update:
            operation = {"action": action, "key": key, **fields}
            command = f"atk config update <<'JSON'\n{json.dumps(operation)}\nJSON"
        return _decide(capsys, command)["permissionDecisionReason"]

    agent("claude")
    key = "claude_payg_account"
    save = question(f"atk config set {key} other", "set", key, value="other")
    reset = question(f"atk config set {key} --clear", "clear", key)
    release = question(f"atk config temporary clear {_KEY}", "temporary-remove", _KEY)
    assert "保存する設定" in save and "アカウント名" in save
    assert "保存値を削除して既定値に戻す" in reset and "アカウント名" in reset
    assert "一時指定を解除" in release and "Codex" in release


def test_confirmed_changes_are_saved_once(
    tmp_path: pathlib.Path,
    agent: Callable[[_Host], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agent("claude")
    operation = {"action": "set", "key": "claude_code_mode", "value": "false"}
    command = f"cd work && {_command(*_ARGUMENTS)}; atk config update <<'JSON'\n{json.dumps(operation, indent=1)}\nJSON"
    decision = _decide(capsys, command)
    assert decision["permissionDecision"] == "ask"
    question = decision["permissionDecisionReason"]
    assert "保存する設定" in question and "Code Mode" in question and "無効" in question
    assert "一時指定" in question and "Codex" in question and _VALUE in question and _UNTIL in question
    assert config_approvals.SUBCOMMAND not in question
    assert not _decide(capsys, "echo parallel", attempt="2")
    payload = {"session_id": "orchestrator", "tool_name": "Bash", "hook_event_name": "PostToolUse"}
    assert posttooluse.main(json.dumps({**payload, "tool_use_id": "use-2", "tool_input": {"command": "echo parallel"}})) == 0
    background = {
        **payload,
        "tool_use_id": "use-1",
        "tool_input": {"command": command},
        "tool_response": {"backgroundTaskId": "job"},
    }
    assert posttooluse.main(json.dumps(background)) == 0

    _approve(monkeypatch, decision)
    assert _main(tmp_path, "config", "temporary", "set", _KEY, "31", "--until", _UNTIL) == 2
    assert _run_update(tmp_path, monkeypatch, {**operation, "value": "true"}) == 2
    assert [_main(tmp_path, "config", *_ARGUMENTS) for _ in range(2)] == [0, 2]
    assert [_run_update(tmp_path, monkeypatch, operation) for _ in range(2)] == [0, 2]


@pytest.mark.parametrize(
    "invalidation", ["same-call", "expired", "other-session", "PermissionDenied", "PostToolUseFailure", "PostToolUse"]
)
def test_confirmation_does_not_outlive_its_command(
    tmp_path: pathlib.Path,
    agent: Callable[[_Host], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    invalidation: str,
) -> None:
    agent("claude")
    _approve(monkeypatch, _decide(capsys, _command(*_ARGUMENTS)))
    if invalidation == "same-call":
        assert not _decide(capsys, "sh change.sh")
    elif invalidation == "expired":
        monkeypatch.setattr(config_confirmations, "VALID_SECONDS", -1)
    elif invalidation == "other-session":
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "another")
    else:
        payload = {
            "session_id": "orchestrator",
            "tool_use_id": "use-1",
            "tool_name": "Bash",
            "tool_input": {"command": _command(*_ARGUMENTS)},
            "hook_event_name": invalidation,
        }
        assert posttooluse.main(json.dumps(payload)) == 0

    assert _main(tmp_path, "config", *_ARGUMENTS) == 2


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_only_the_confirmed_shell_consumes_its_change(
    tmp_path: pathlib.Path,
    agent: Callable[[_Host], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    order: tuple[str, str],
) -> None:
    agent("claude")
    command = _command(*_ARGUMENTS)
    assert _decide(capsys, command, attempt="denied")["permissionDecision"] == "ask"
    assert not _decide(capsys, "sh change.sh", attempt="other")
    assert _main(tmp_path, "config", *_ARGUMENTS) == 2
    pending = {key: _decide(capsys, command, attempt=key) for key in ("a", "b")}
    for key in order:
        _approve(monkeypatch, pending[key])
        assert [_main(tmp_path, "config", *_ARGUMENTS) for _ in range(2)] == [0, 2]
        payload = {
            "session_id": "orchestrator",
            "tool_name": "Bash",
            "tool_use_id": f"use-{key}",
            "tool_input": pending[key]["updatedInput"],
            "hook_event_name": "PostToolUse",
        }
        assert posttooluse.main(json.dumps(payload)) == 0


@pytest.mark.parametrize("host", _HOST_ENVIRONMENTS)
def test_unprotected_changes_need_no_approval(
    tmp_path: pathlib.Path, agent: Callable[[_Host], None], monkeypatch: pytest.MonkeyPatch, host: _Host
) -> None:
    agent(host)
    assert _main(tmp_path, "config", "set", "session_review_auto_start", "false") == 0
    assert _main(tmp_path, "config", "temporary", "set", "review_models", "claude:opus/medium") == 0
    assert _main(tmp_path, "config", "temporary", "clear", "review_models") == 0
    for operation in (
        {"action": "set", "key": "session_review_auto_start", "value": "true"},
        {"action": "clear", "key": "session_review_auto_start"},
        {"action": "temporary", "key": "review_models", "value": "claude:opus/medium"},
    ):
        assert _run_update(tmp_path, monkeypatch, operation) == 0


_MODEL = ("temporary", "set", "execute_models", "claude:sonnet/medium")
_MODEL_UPDATE = {"action": "temporary", "key": _MODEL[2], "value": _MODEL[3]}


@pytest.mark.parametrize("engine", ["claude", "codex", "gemini"])
def test_shared_budget_deadline_needs_approval(tmp_path, agent, monkeypatch, capsys, engine):
    key = f"{engine}_payg_weekly_budget_usd"
    _write_config(tmp_path, {key: "0", "codex_payg_provider": "fixture"})
    config_usage.update_temporary(key, "20", _UNTIL)
    agent("codex")
    for until in (None, "2099-02-01T12:00:00+09:00", "2098-01-01T12:00:00+09:00"):
        assert _main(tmp_path, "config", *_MODEL, *(("--until", until) if until else ())) == 2
        assert config_approvals.SUBCOMMAND in capsys.readouterr().err
        assert _run_update(tmp_path, monkeypatch, {**_MODEL_UPDATE, "until": until}) == 2
        assert config_approvals.SUBCOMMAND in capsys.readouterr().err
        assert usage_settings.read_settings() == {"values": {key: "20"}, "until": _UNTIL}
    assert _main(tmp_path, "config", *_MODEL, "--until", "2099-01-01T03:00:00+00:00") == 0
    assert _run_update(tmp_path, monkeypatch, {**_MODEL_UPDATE, "action": "temporary-value"}) == 0
    assert _main(tmp_path, "config", "temporary", "clear", _MODEL[2]) == 0
    assert config_resolution.resolve_mutable_setting(key) == "20"
    monkeypatch.setattr(time, "time", lambda: usage_settings.deadline(_UNTIL) + 1)
    assert config_resolution.resolve_mutable_setting(key) == "0"
    if engine == "codex":
        with pytest.raises(payg_spending.Refused, match="週予算"):
            config_resolution.open_payg_turn(engine, launch="test", turn="1", model=None, role="execute")
    assert _main(tmp_path, "config", *_MODEL) == 0
    assert key not in usage_settings.temporary_settings()


def test_model_change_approval_covers_only_shown_budgets(tmp_path, agent, notes, monkeypatch, capsys):
    config_usage.update_temporary(_KEY, "20", _UNTIL)
    filename = _request(tmp_path, capsys, *_MODEL)
    message = entries.entry_path(notes, filename).read_text(encoding="utf-8")
    assert message.count(_command(*_MODEL)) == 1
    assert message.count("明示解除まで") == 1
    assert f"| `共通の期限` | {_UNTIL} | 明示解除まで |" in message
    _answer(notes, filename, config_approvals.ALLOW_CHOICE)
    agent("claude")
    config_usage.update_temporary(_KEY, "50", _UNTIL)
    question = _decide(capsys, _command(*_MODEL))["permissionDecisionReason"]
    assert "Codex" in question and "50" in question and "明示解除まで" in question
    assert _main(tmp_path, "config", *_MODEL) == 2
    config_usage.update_temporary(_KEY, "20", _UNTIL)
    assert _main(tmp_path, "config", *_MODEL) == 0
    assert usage_settings.read_settings()["until"] is None
    operation = {**_MODEL_UPDATE, "until": _UNTIL}
    _approve(monkeypatch, _decide(capsys, config_approvals.command_text(["update"], operation), attempt="2"))
    assert _run_update(tmp_path, monkeypatch, operation) == 0
    assert usage_settings.read_settings()["until"] == _UNTIL


@pytest.mark.parametrize("update", [True, False])
def test_budget_added_after_authorization_keeps_deadline(tmp_path, agent, monkeypatch, update):
    agent("codex")
    check = config_stage_models.check_new_candidates

    def add_budget(key, value, **kwargs):
        check(key, value, **kwargs)
        if key == _MODEL[2]:
            config_usage.update_temporary(_KEY, "20", _UNTIL)

    monkeypatch.setattr(config_stage_models, "check_new_candidates", add_budget)
    result = _run_update(tmp_path, monkeypatch, _MODEL_UPDATE) if update else _main(tmp_path, "config", *_MODEL)
    assert result == 2
    assert usage_settings.read_settings() == {"values": {_KEY: "20"}, "until": _UNTIL}


def test_user_terminal_saves_protected_changes(tmp_path: pathlib.Path, notes: pathlib.Path, monkeypatch) -> None:
    del notes
    assert _main(tmp_path, "config", *_ARGUMENTS) == 0
    assert _main(tmp_path, "config", "set", "claude_code_mode", "false") == 0
    assert _run_update(tmp_path, monkeypatch, {"action": "clear", "key": "claude_code_mode"}) == 0


_CHANGE = "atk config set claude_code_mode false"
_OPERATION = json.dumps({"action": "set", "key": "claude_code_mode", "value": "false"})


@pytest.mark.skipif(sys.platform == "win32", reason="bashで書き方の違いを実行する")
@pytest.mark.parametrize(
    "script",
    [
        _CHANGE,
        f"if true; then {_CHANGE}; fi",
        f"for i in 1 2; do {_CHANGE}; done",
        "K=claude_code_mode; atk config set $K false",
        "echo claude_code_mode | xargs -I@ atk config set @ false",
        f"main() {{ {_CHANGE}; }}; main",
        f"bash <<'E'\n{_CHANGE}\nE",
        f"bash -c '{_CHANGE}'",
        f"eval '{_CHANGE}'",
        f"atk config update <<'E'\n{_OPERATION}\nE",
        f"echo '{_OPERATION}' > operation.json; atk config update < operation.json",
    ],
)
def test_no_way_of_writing_saves_without_approval(tmp_path: pathlib.Path, notes: pathlib.Path, script: str) -> None:
    binary = tmp_path / "bin" / "atk"
    binary.parent.mkdir()
    binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{atk.__file__}" "$@"\n', encoding="utf-8")
    binary.chmod(0o755)
    environment = {
        "PATH": f"{binary.parent}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "PYTHONPATH": str(pathlib.Path(atk.__file__).parents[1]),
        "AGENT_TOOLKIT_PRIVATE_NOTES": str(notes),
        **_HOST_ENVIRONMENTS["claude"],
    }
    result = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=120, check=False
    )

    assert "ユーザーの承認が要ります" in result.stderr
    assert "claude_code_mode" not in "".join(
        path.read_text(encoding="utf-8") for path in (tmp_path / "home").rglob("config.json")
    )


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


@pytest.mark.parametrize("host", _HOST_ENVIRONMENTS)
def test_pace_release_until_reset_and_return_need_no_approval(
    tmp_path: pathlib.Path, agent: Callable[[_Host], None], capsys: pytest.CaptureFixture[str], host: _Host
) -> None:
    reset = _observe_weekly_reset()
    agent(host)
    for arguments in (
        _release(reset),
        _release(reset + 1),
        _release(reset - 3600),
        _RESERVE_CLEAR,
        (*_RESERVE_CLEAR, "--json"),
    ):
        for redirect in ("", " 2>&1", " > out.json"):
            command = _command(*arguments) + redirect
            assert "permissionDecision" not in _decide(capsys, command, codex=host == "codex"), command
        assert _main(tmp_path, "config", *arguments) == 0


@pytest.mark.parametrize("host", _HOST_ENVIRONMENTS)
def test_other_temporary_changes_stay_protected(
    tmp_path: pathlib.Path, agent: Callable[[_Host], None], capsys: pytest.CaptureFixture[str], host: _Host
) -> None:
    reset = _observe_weekly_reset()
    agent(host)
    until = _release(reset)[-1]
    for arguments in (
        _release(reset + 86400),
        ("temporary", "set", _RESERVE, "off"),
        ("temporary", "set", _RESERVE, "on", "--until", until),
        ("temporary", "set", _KEY, _VALUE, "--until", until),
        ("temporary", "clear", _KEY),
        ("temporary", "clear"),
        ("set", "claude_payg_weekly_budget_usd", "10"),
        ("set", "account_settings", "{}"),
    ):
        for redirect in ("", " 2>&1", " > out.json"):
            decision = _decide(capsys, _command(*arguments) + redirect, codex=host == "codex").get("permissionDecision")
            assert decision == ("ask" if host in ("claude", "antigravity") else None), (arguments, redirect)
        assert not _decide(capsys, "ls")
        assert _main(tmp_path, "config", *arguments) == 2, arguments


def test_release_past_the_reset_shows_the_command_without_approval(
    tmp_path: pathlib.Path, agent: Callable[[_Host], None], capsys: pytest.CaptureFixture[str]
) -> None:
    def refused(deadline: float) -> str:
        assert _main(tmp_path, "config", *_release(deadline)) == 2
        return capsys.readouterr().err

    agent("delegated-claude")
    reset = _observe_weekly_reset(observed=False)
    assert "atk config usage --refresh" in refused(reset)
    passed = _observe_weekly_reset(remaining=-60)
    reason = refused(passed + 7 * 86400)
    assert "atk config usage --refresh" in reason and "off --until" not in reason
    reset = _observe_weekly_reset()
    suggested = re.search(r"`atk config (temporary set claude_weekly_reserve off --until [^`]+)`", refused(reset + 86400))
    assert suggested is not None
    assert _main(tmp_path, "config", *suggested[1].split()) == 0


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
