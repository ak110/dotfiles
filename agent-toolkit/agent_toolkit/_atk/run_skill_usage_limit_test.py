"""run skill usage limitの契約を検証する。"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import time
import types

import pytest

from agent_toolkit._atk import claude_connection, orchestrator, run_skill, run_skill_execution, run_skill_state
from agent_toolkit._common import claude_usage_limit
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing.config_support import observe_stopping_subscriptions
from agent_toolkit._testing.run_skill_support import (
    _engine_env,
    _Env,
    _log_files,
    _records,
    _run,
    _startup_input,
    set_orchestrate_environment,
)

__all__ = ["_engine_env"]


def test_usage_limit_retries_same_claude_candidate(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """可用性判定がClaudeの利用上限を返した場合は次の候補へ進まず、解除を待って同じ候補を判定し直す。"""
    set_orchestrate_environment(monkeypatch, "claude:opus/high,codex:gpt-5.6-sol/low")
    monkeypatch.setenv("FAKE_PROBE_REJECT_COUNT", "1")
    sleeps: list[float] = []
    monkeypatch.setattr(orchestrator, "time", types.SimpleNamespace(sleep=sleeps.append, time=time.time))

    code, _out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 0, err
    assert [record["name"] for record in _records(engine_env, "probe")] == ["claude", "claude"]
    assert sleeps == [claude_usage_limit.RECHECK_SECONDS]
    assert _records(engine_env, "session")[0]["name"] == "claude"
    assert "利用上限の解除待ち: claude:opus/high" in _log_files(engine_env)[0].read_text(encoding="utf-8")


@pytest.mark.parametrize("engine,limit_type", [("claude", "five_hour"), ("claude", "seven_day"), ("codex", "")])
@pytest.mark.parametrize("progress", [False, True])
def test_usage_limit_resumes_work_conversation_outside_timeout(
    engine_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    engine: str,
    limit_type: str,
    progress: bool,
) -> None:
    limit_policies.use(monkeypatch, engine, wait="always")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", "0")
    set_orchestrate_environment(monkeypatch, f"{engine}:test-model/high")
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "2")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", limit_type)
    monkeypatch.setenv("CODEX_HOME", str(engine_env.state / "codex"))
    observe_stopping_subscriptions()
    monkeypatch.setattr(sys.stderr, "isatty", lambda: progress)
    sleeps: list[float] = []
    timeouts: list[float] = []
    clock = [1000.0]
    monotonic = [0.0]
    real_run_locked = run_skill.run_locked

    def sleep(delay: float) -> None:
        sleeps.append(delay)
        clock[0] += delay
        monotonic[0] += delay

    def run_with_activity(*args, wait_session, **kwargs) -> int:
        def timed_wait(*wait_args, timeout: float, **wait_kwargs) -> int:
            result = wait_session(*wait_args, timeout=timeout, **wait_kwargs)
            timeouts.append(timeout)
            monotonic[0] += 0.5
            return result

        return real_run_locked(*args, wait_session=timed_wait, **kwargs)

    fake_time = types.SimpleNamespace(time=lambda: clock[0], monotonic=lambda: monotonic[0], sleep=sleep)
    monkeypatch.setattr(run_skill, "time", fake_time)
    monkeypatch.setattr(run_skill_state, "time", fake_time)
    monkeypatch.setattr(run_skill, "run_locked", run_with_activity)
    code, out, err = _run(["--target-repo", str(engine_env.repo), "--timeout", "2", "resume-skill"], capsys)
    assert code == 0, err
    assert out.startswith("成功: ") and len(out.splitlines()) == 1
    assert sleeps == [10, 300]
    assert timeouts == [2, 1.5, 1]
    sessions = _records(engine_env, "session")
    assert len(sessions) == 3
    assert all(session["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "0" for session in sessions)
    if engine == "claude":
        assert all(session["env"]["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] == "0" for session in sessions)
    first = sessions[0]["argv"]
    for session in sessions[1:]:
        argv = session["argv"]
        if engine == "claude":
            assert argv[argv.index("--resume") + 1] == first[first.index("--session-id") + 1]
            assert "--session-id" not in argv
        else:
            assert argv[:3] == ["codex", "exec", "resume"]
            assert argv[-2] == "01234567-89ab-cdef-0123-456789abcdef"
        assert argv[-1].startswith('<atk-auto source="run-skill" kind="usage-limit-resume">')
        assert argv[argv.index("--model") + 1] == "test-model"
        data = _startup_input(session, monkeypatch, capsys, source="resume")
        assert data == json.loads(sessions[0]["env"]["AGENT_TOOLKIT_SESSION_START_INPUT"])
    log = _log_files(engine_env)[0].read_text(encoding="utf-8")
    assert log.count("利用上限の解除待ち:") == 2
    run_ids = {session["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"] for session in sessions}
    assert len(run_ids) == 1 and None not in run_ids
    reports = list((pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"]) / "2026/10").glob("*.md"))
    assert len(reports) == 1
    saved = reports[0].read_text(encoding="utf-8")
    assert next(iter(run_ids)) in saved
    assert saved.count("再開後の報告更新") == 2


@pytest.mark.parametrize(
    "engine,limit_type,policy",
    [("codex", "", "never")],
)
def test_usage_limit_outside_wait_policy_returns_failure(
    engine_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    engine: str,
    limit_type: str,
    policy: str,
) -> None:
    """解除を待たない設定は公開CLIから元の失敗を返し、会話の自動再開を行わない。"""
    set_orchestrate_environment(monkeypatch, f"{engine}:test-model/high")
    limit_policies.use(monkeypatch, engine, wait=policy)
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", limit_type)
    monkeypatch.setenv("CODEX_HOME", str(engine_env.state / "codex"))
    observe_stopping_subscriptions()
    sleeps: list[float] = []
    monkeypatch.setattr(run_skill, "time", types.SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=sleeps.append))
    code, out, err = _run(["--target-repo", str(engine_env.repo), "nonwaiting-skill"], capsys)
    assert code == 1 and not out
    assert "異常終了" in err
    assert len(_records(engine_env, "session")) == 1
    assert not sleeps


def test_claude_session_retry_waits_without_waiting_for_cli_exit(engine_env, monkeypatch, capsys):
    set_orchestrate_environment(monkeypatch, "claude:test-model/high")
    sleeps: list[float] = []
    monkeypatch.setattr(run_skill, "time", types.SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=sleeps.append))
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", "seven_day")
    monkeypatch.setenv("FAKE_USAGE_LIMIT_RETRY", "1")
    code, _out, err = _run(["--target-repo", str(engine_env.repo), "--timeout", "60", "nonwaiting-skill"], capsys)
    assert code == 0, err
    assert len(_records(engine_env, "session")) == 2
    assert sleeps == [claude_usage_limit.RECHECK_SECONDS]


def test_alternative_connection_recheck_reports_resumed_after_wait(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    limit_policies.use(monkeypatch, "claude", wait="always")
    set_orchestrate_environment(monkeypatch, "claude:test-model/high")
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", "five_hour")
    inherit = run_skill_execution._connection.Connection("inherit")  # pylint: disable=protected-access
    monkeypatch.setattr(
        run_skill_execution._connection,  # pylint: disable=protected-access
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates(
            (inherit, run_skill_execution._connection.Connection("payg")),  # pylint: disable=protected-access
            role="orchestrate",
        ),
    )
    selections: list[int] = []

    def select(candidates, _env, _cwd, context):
        selections.append(len(selections))
        orchestrator_name, model, effort = candidates[0]
        if len(selections) == 2:
            limit = claude_usage_limit.UsageLimitState("rejected", "five_hour", None)
            context.record_wait(f"{orchestrator_name}:{model}/{effort}", limit, 5.0)
        return orchestrator_name, model, effort, None, inherit

    monkeypatch.setattr(run_skill_execution._orchestrator, "select_available_with_provider", select)  # pylint: disable=protected-access
    events: list[str] = []
    real_run_locked = run_skill.run_locked

    def run_with_observer(args, *rest, **kwargs) -> int:
        args.observe_start = lambda event, _detail: events.append(event)
        return real_run_locked(args, *rest, **kwargs)

    monkeypatch.setattr(run_skill, "run_locked", run_with_observer)
    code, _out, err = _run(["--target-repo", str(engine_env.repo), "resume-skill"], capsys)
    assert code == 0, err
    assert len(selections) == 2
    assert events == ["launched", "usage_limit_wait", "resumed"]
    assert len(_records(engine_env, "session")) == 2


@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.parametrize("configured", [False, True])
def test_codex_subscription_probe_launch_and_resume_use_same_provider(engine_env, monkeypatch, capsys, revoke, configured):
    from agent_toolkit._atk import codex_connection
    from agent_toolkit._common import usage_settings

    set_orchestrate_environment(monkeypatch, "codex:test-model/high")
    limit_policies.use(monkeypatch, "codex", wait="always")
    if configured:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_PROVIDER", "other")
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("CODEX_HOME", str(engine_env.state / "codex"))
    observe_stopping_subscriptions()
    monkeypatch.setattr(codex_connection, "chatgpt_login", lambda _env: True)

    def wait(_seconds):
        if revoke:
            usage_settings.record_metadata(
                "codex", {"individual_limit": None, "credits": {"hasCredits": True, "unlimited": False}}
            )

    monkeypatch.setattr(run_skill, "time", types.SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=wait))
    code, _out, err = _run(["--target-repo", str(engine_env.repo), "resume-skill"], capsys)
    assert (code != 0) is revoke, err
    probes, sessions = _records(engine_env, "probe"), _records(engine_env, "session")
    assert len(probes) == 1
    assert len(sessions) == (1 if revoke else 2)
    assert all('model_provider="openai"' in record["argv"] for record in [*probes, *sessions])
