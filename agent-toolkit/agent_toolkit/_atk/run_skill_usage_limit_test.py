from __future__ import annotations

import json
import os
import pathlib
import sys
import time
import types

import pytest

from agent_toolkit._atk import (
    claude_connection,
    claude_release,
    config_resolution,
    orchestrator,
    run_skill,
    run_skill_execution,
    run_skill_state,
)
from agent_toolkit._common import claude_usage_limit, payg_spending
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


def _advancing_clock(monkeypatch: pytest.MonkeyPatch, module: types.ModuleType) -> list[float]:
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    start = time.time()
    clock = types.SimpleNamespace(time=lambda: start + sum(sleeps), monotonic=time.monotonic, sleep=sleep)
    monkeypatch.setattr(module, "time", clock)
    return sleeps


@pytest.mark.parametrize("candidates", ["claude:opus/high,codex:gpt-5.6-sol/low", "claude:opus/high"])
def test_nonwaiting_probe_skips_to_the_next_candidate_or_waits(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], candidates: str
) -> None:
    limit_policies.use(monkeypatch, "claude", wait="never")
    set_orchestrate_environment(monkeypatch, candidates)
    monkeypatch.setenv("FAKE_PROBE_REJECT_COUNT", "1")
    sleeps = _advancing_clock(monkeypatch, orchestrator)
    code, _out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)
    assert code == 0, err
    expected = "codex" if "codex" in candidates else "claude"
    assert [record["name"] for record in _records(engine_env, "probe")] == ["claude", expected]
    assert _records(engine_env, "session")[0]["name"] == expected
    assert bool(sleeps) is (expected == "claude")


def test_usage_limit_retries_same_claude_candidate(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    set_orchestrate_environment(monkeypatch, "claude:opus/high,codex:gpt-5.6-sol/low")
    monkeypatch.setenv("FAKE_PROBE_REJECT_COUNT", "1")
    sleeps = _advancing_clock(monkeypatch, orchestrator)

    code, _out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 0, err
    assert [record["name"] for record in _records(engine_env, "probe")] == ["claude", "claude"]
    assert sleeps == pytest.approx([claude_usage_limit.RECHECK_SECONDS])
    assert _records(engine_env, "session")[0]["name"] == "claude"
    assert "利用上限の解除待ち: claude:opus/high" in _log_files(engine_env)[0].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("wait", "limit_type", "candidates", "engines"),
    [
        ("never", "five_hour", "claude:opus/high,codex:gpt-5.6-sol/low", ["claude", "codex"]),
        ("never", "seven_day", "claude:opus/high", ["claude", "claude"]),
        ("five-hour", "five_hour", "claude:opus/high,codex:gpt-5.6-sol/low", ["claude", "claude"]),
        ("five-hour", "seven_day", "claude:opus/high,codex:gpt-5.6-sol/low", ["claude", "codex"]),
        ("always", "seven_day", "claude:opus/high,codex:gpt-5.6-sol/low", ["claude", "claude"]),
    ],
)
def test_claude_limit_continues_by_the_decision(
    engine_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wait: str,
    limit_type: str,
    candidates: str,
    engines: list[str],
) -> None:
    limit_policies.use(monkeypatch, "claude", wait=wait)
    set_orchestrate_environment(monkeypatch, candidates)
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", limit_type)
    monkeypatch.setenv("CODEX_HOME", str(engine_env.state / "codex"))
    observe_stopping_subscriptions()
    sleeps = _advancing_clock(monkeypatch, run_skill)
    code, out, err = _run(["--target-repo", str(engine_env.repo), "resume-skill"], capsys)
    assert code == 0, err + _log_files(engine_env)[0].read_text(encoding="utf-8")
    assert len(out.splitlines()) == 1
    sessions = _records(engine_env, "session")
    assert [session["name"] for session in sessions] == engines
    first, last = sessions
    handed_off = engines[-1] == "codex"
    assert bool(sleeps) is not handed_off
    previous = first["argv"][first["argv"].index("--session-id") + 1]
    assert previous in last["argv"][-1] if handed_off else previous in last["argv"]
    assert "残る作業だけを続ける" in last["argv"][-1] or not handed_off
    assert first["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"] == last["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"]


@pytest.mark.parametrize(
    ("continue_with", "available", "expected"),
    [
        ("connection", {"payg", "codex"}, ["claude", "claude"]),
        ("candidate", {"payg", "codex"}, ["claude", "codex"]),
        ("connection", {"codex"}, ["claude", "codex"]),
        ("candidate", {"payg"}, ["claude", "claude"]),
    ],
)
def test_claude_limit_uses_the_decided_order(
    engine_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    continue_with: str,
    available: set[str],
    expected: list[str],
) -> None:
    limit_policies.use(monkeypatch, "claude", wait="never", continue_with=continue_with)
    set_orchestrate_environment(monkeypatch, "claude:opus/high,codex:gpt-5.6-sol/low")
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", "seven_day")
    monkeypatch.setenv("CODEX_HOME", str(engine_env.state / "codex"))
    observe_stopping_subscriptions()
    inherit, payg = claude_connection.Connection("inherit"), claude_connection.Connection("payg")
    monkeypatch.setattr(
        run_skill_execution._connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates((inherit, payg), role="orchestrate"),
    )
    asked: list[tuple[str, bool]] = []

    def select(candidates, _env, _cwd, context):
        name, model, effort = candidates[0]
        asked.append((name, context.wait_for_limits))
        if len(asked) > 1 and ("payg" if name == "claude" else name) not in available:
            raise orchestrator.NoAvailableCandidateError(name, 1, "上限")
        return name, model, effort, None, (context.claude_connection or inherit) if name == "claude" else None

    monkeypatch.setattr(config_resolution, "payg_turn_fits", lambda *_a, **_kw: True)
    monkeypatch.setattr(config_resolution, "open_payg_turn", lambda *_a, **_kw: None)
    monkeypatch.setattr(orchestrator, "select_available_with_provider", select)
    code, _out, err = _run(["--target-repo", str(engine_env.repo), "resume-skill"], capsys)
    assert code == 0, err
    assert [session["name"] for session in _records(engine_env, "session")] == expected
    assert asked[1][1] is False, "ほかに続ける先がある間は、候補の判定の中で解除を待たない"


@pytest.mark.parametrize("candidates", ["claude:opus/high,codex:gpt-5.6-sol/low", "claude:opus/high"])
@pytest.mark.parametrize("wait", [None, "always", "never"])
def test_payg_refused_by_the_weekly_budget_moves_on(
    engine_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wait: str | None,
    candidates: str,
) -> None:
    if wait is not None:
        limit_policies.use(monkeypatch, "claude", wait=wait)
    set_orchestrate_environment(monkeypatch, candidates)
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", "seven_day")
    monkeypatch.setenv("CODEX_HOME", str(engine_env.state / "codex"))
    observe_stopping_subscriptions()
    inherit, payg = claude_connection.Connection("inherit"), claude_connection.Connection("payg")
    connections = run_skill_execution._connection
    monkeypatch.setattr(
        connections, "candidates", lambda *_a, **_kw: claude_connection.Candidates((inherit, payg), role="orchestrate")
    )
    monkeypatch.setattr(connections, "apply_current_settings", lambda connection, **_kw: connection)
    launched: list[str] = []
    environment = connections.connection_environment

    def record_connection(env, connection):
        launched.append(connection.kind)
        return environment(env, inherit)

    monkeypatch.setattr(connections, "connection_environment", record_connection)
    sleeps = _advancing_clock(monkeypatch, run_skill)
    selected: list[str] = []

    def select(items, _env, _cwd, _context):
        name, model, effort = items[0]
        selected.append(name)
        connection = (payg if len(selected) > 1 else inherit) if name == "claude" else None
        return name, model, effort, None, connection

    monkeypatch.setattr(orchestrator, "select_available_with_provider", select)
    refusals: list[str] = []

    def refuse(engine: str, **_kwargs: object) -> None:
        refusals.append(engine)
        raise payg_spending.Refused("見込み額が週予算の残りを超える")

    monkeypatch.setattr(config_resolution, "payg_turn_fits", lambda *_a, **_kw: not refusals)
    monkeypatch.setattr(config_resolution, "open_payg_turn", refuse)
    code, _out, err = _run(["--target-repo", str(engine_env.repo), "resume-skill"], capsys)
    assert code == 0, err
    handed_off = wait == "never" and "codex" in candidates
    sessions = _records(engine_env, "session")
    assert [session["name"] for session in sessions] == ["claude", "codex" if handed_off else "claude"]
    assert bool(sleeps) is not handed_off
    if not handed_off:
        first, last = (session["argv"] for session in sessions)
        assert last[last.index("--resume") + 1] == first[first.index("--session-id") + 1]
    assert refusals == ([] if wait == "always" else ["claude"])


@pytest.mark.parametrize("wait", [None, "always"])
@pytest.mark.parametrize("fits", [True, False])
def test_startup_limit_uses_payg_only_when_allowed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, wait: str | None, fits: bool
) -> None:
    if wait is not None:
        limit_policies.use(monkeypatch, "claude", wait=wait)
    subscription, payg = claude_connection.Connection("subscription"), claude_connection.Connection("payg")

    def connections(*_args: object, payg_mode: str = "all", **_kwargs: object) -> claude_connection.Candidates:
        items = {"exclude": (subscription,), "only": (payg,)}.get(payg_mode, (subscription, payg))
        return claude_connection.Candidates(items, role="orchestrate")

    monkeypatch.setattr(claude_connection, "candidates", connections)
    monkeypatch.setattr(config_resolution, "payg_turn_fits", lambda *_a, **_kw: fits)
    probed: list[str] = []

    def probe(_engine, _models, _env, _cwd, _candidate, context, **_kwargs):
        probed.append(context.claude_connection.kind)
        limited = probed == ["subscription"]
        return (claude_usage_limit.UsageLimitState("rejected", "seven_day", None), None) if limited else None

    monkeypatch.setattr(orchestrator, "_probe_candidate", probe)
    sleeps = _advancing_clock(monkeypatch, orchestrator)
    context = orchestrator.ProbeContext(title=None, prompt="ok")
    selected = orchestrator.select_available_with_provider([("claude", "opus", "high")], {}, tmp_path, context)[4]
    assert selected is not None
    moves = wait is None and fits
    assert (selected.kind, bool(sleeps)) == (("payg", False) if moves else ("subscription", True))
    assert "payg" not in probed or moves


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
    [("codex", "", "never"), ("codex", "seven_day", "five-hour")],
)
def test_usage_limit_outside_wait_policy_returns_failure(
    engine_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    engine: str,
    limit_type: str,
    policy: str,
) -> None:
    set_orchestrate_environment(monkeypatch, f"{engine}:test-model/high")
    limit_policies.use(monkeypatch, engine, wait=policy)
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", limit_type)
    monkeypatch.setenv("CODEX_HOME", str(engine_env.state / "codex"))
    observe_stopping_subscriptions()
    sleeps = _advancing_clock(monkeypatch, run_skill)
    code, out, err = _run(["--target-repo", str(engine_env.repo), "nonwaiting-skill"], capsys)
    assert code == 1 and not out
    assert "異常終了" in err
    assert len(_records(engine_env, "session")) == 1
    assert not sleeps


@pytest.mark.parametrize(("policy", "limit_type"), [("never", ""), ("five-hour", "seven_day")])
def test_codex_limit_hands_off_to_another_candidate(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], policy: str, limit_type: str
) -> None:
    set_orchestrate_environment(monkeypatch, "codex:gpt-5.6-sol/low,claude:opus/high")
    limit_policies.use(monkeypatch, "codex", wait=policy)
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", limit_type)
    monkeypatch.setenv("CODEX_HOME", str(engine_env.state / "codex"))
    observe_stopping_subscriptions()
    sleeps = _advancing_clock(monkeypatch, run_skill)
    code, _out, err = _run(["--target-repo", str(engine_env.repo), "resume-skill"], capsys)
    assert code == 0, err
    first, last = _records(engine_env, "session")
    assert (first["name"], last["name"]) == ("codex", "claude")
    assert "01234567-89ab-cdef-0123-456789abcdef" in last["argv"][-1]
    assert not sleeps


def test_resumed_codex_keeps_the_known_session_when_it_stops_before_announcing_it(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    set_orchestrate_environment(monkeypatch, "codex:test-model/high")
    limit_policies.use(monkeypatch, "codex", wait="never")
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "2")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", "")
    monkeypatch.setenv("FAKE_RESUME_WITHOUT_THREAD_STARTED", "1")
    monkeypatch.setenv("CODEX_HOME", str(engine_env.state / "codex"))
    observe_stopping_subscriptions()
    assert _run(["--target-repo", str(engine_env.repo), "resume-skill"], capsys)[0] == 1
    run_id = _records(engine_env, "session")[0]["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"]

    code, _out, err = _run(["--resume", run_id], capsys)

    assert code == 1 and "利用上限" in err
    limit_policies.use(monkeypatch, "codex", wait="always")
    code, _out, err = _run(["--resume", run_id], capsys)
    assert code == 0, err
    sessions = _records(engine_env, "session")
    assert all("01234567-89ab-cdef-0123-456789abcdef" in session["argv"] for session in sessions[1:])


def test_claude_session_retry_waits_without_waiting_for_cli_exit(engine_env, monkeypatch, capsys):
    set_orchestrate_environment(monkeypatch, "claude:test-model/high")
    sleeps = _advancing_clock(monkeypatch, run_skill)
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", "seven_day")
    monkeypatch.setenv("FAKE_USAGE_LIMIT_RETRY", "1")
    code, _out, err = _run(["--target-repo", str(engine_env.repo), "--timeout", "60", "nonwaiting-skill"], capsys)
    assert code == 0, err
    assert len(_records(engine_env, "session")) == 2
    assert sleeps == pytest.approx([claude_usage_limit.RECHECK_SECONDS])


@pytest.mark.parametrize(("recovers_after", "waited"), [(2, 600), (None, 7200)])
def test_weekly_limit_follows_the_early_recovery_without_relaunching(
    engine_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    recovers_after: int | None,
    waited: float,
) -> None:
    set_orchestrate_environment(monkeypatch, "claude:test-model/high")
    monkeypatch.setenv("FAKE_SESSION_LIMIT_COUNT", "1")
    monkeypatch.setenv("FAKE_LIMIT_TYPE", "seven_day")
    sleeps = _advancing_clock(monkeypatch, run_skill)
    monkeypatch.setenv("FAKE_LIMIT_RESETS_AT", str(int(run_skill.time.time()) + 7200))
    inherit, payg = claude_connection.Connection("inherit"), claude_connection.Connection("payg")
    monkeypatch.setattr(
        run_skill_execution._connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates((inherit, payg), role="orchestrate"),
    )
    monkeypatch.setattr(config_resolution, "payg_turn_fits", lambda *_a, **_kw: False)
    probed: list[float] = []

    def select(candidates, _env, _cwd, _context):
        probed.append(sum(sleeps))
        name, model, effort = candidates[0]
        return name, model, effort, None, inherit

    monkeypatch.setattr(orchestrator, "select_available_with_provider", select)
    recovery = types.SimpleNamespace(
        claude_usage_recovered=lambda *_args: recovers_after is not None and len(sleeps) >= recovers_after
    )
    monkeypatch.setattr(claude_release.launch_admission_port, "admissions", lambda: recovery)
    events: list[str] = []
    real_run_locked = run_skill.run_locked

    def run_with_observer(args, *rest, **kwargs) -> int:
        args.observe_start = lambda event, _detail: events.append(event)
        return real_run_locked(args, *rest, **kwargs)

    monkeypatch.setattr(run_skill, "run_locked", run_with_observer)
    code, _out, err = _run(["--target-repo", str(engine_env.repo), "resume-skill"], capsys)
    assert code == 0, err
    assert max(sleeps) <= 300 and sum(sleeps) == pytest.approx(waited, abs=30)
    assert probed == [0], "待つ間に、有料の接続を確かめるだけの起動を繰り返さない"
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
