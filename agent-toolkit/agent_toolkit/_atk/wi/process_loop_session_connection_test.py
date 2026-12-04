# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
"""統括の認証接続とproviderの選択・保存・再開を検証する。"""

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Any

import pytest

from agent_toolkit._atk import (
    claude_connection,
    config,
    config_env,
    config_resolution,
    config_settings,
    lane,
    orchestrator,
    usage_refresh,
)
from agent_toolkit._atk.wi import (
    process_loop_cli_monitor,
    process_loop_connection,
    process_loop_log,
    process_loop_schedule,
    process_loop_session_argv,
)
from agent_toolkit._atk.wi import process_loop_env as _pl_env
from agent_toolkit._atk.wi import process_loop_session as _pl_session
from agent_toolkit._common import display_time, service_distribution, session_registry, usage_observation
from agent_toolkit._testing import late_descendant
from agent_toolkit._testing.process_loop_session_support import (
    _ORIGINAL_CODEX_SESSION,
    _codex_probes,
    _configure_codex_orchestrator,
    _connection_launch,
    _provider_option,
    _run_claude_session,
)
from agent_toolkit._testing.process_loop_session_support import _isolate_process_loop_commands as _isolate_process_loop_commands


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_only_claude_process_loop_launch_passes_the_published_mcp_root(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
) -> None:
    setting = service_distribution.PROCESS_LOOP_MCP_ROOT_ENV
    root = tmp_path / "published"
    observed = []

    def prepare(environment: dict[str, str], cwd: pathlib.Path, **_kwargs: object) -> None:
        assert cwd == tmp_path
        assert environment[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] == "coordinator"
        environment[setting] = str(root)

    def run(
        argv: list[str], environment: dict[str, str], cwd: pathlib.Path, **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert cwd == tmp_path
        observed.append(environment.get(setting))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(service_distribution, "prepare_process_loop_mcp_environment", prepare)
    monkeypatch.setattr(process_loop_cli_monitor, "run_cli_session", run)
    monkeypatch.setattr(_pl_session, "_publish_session_result", lambda *_args, **_kwargs: None)
    assert _pl_session._run_started_process_session(  # pylint: disable=protected-access
        tmp_path,
        {_pl_env.PROCESS_LOOP_SESSION_ID_ENV: "coordinator", setting: "inherited"},
        session_argv=[engine],
        hook_debug_log=None,
        orchestrator=engine,
        model="test",
        effort="high",
        on_session_finished=lambda _completed: None,
        on_session_started=None,
        on_process_started=None,
    )
    assert observed == [str(root) if engine == "claude" else None]


@pytest.mark.parametrize("resume", [None, "inherit", "legacy"])
def test_unconfigured_process_session_preserves_parent_auth(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, resume: str | None
) -> None:
    """未設定時とその会話の再開では、親のAPIキーと設定による通常の認証解決を保つ。"""
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV_FILE", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "parent-test-key")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    if resume:
        session_registry.publish(
            resume,
            state=session_registry.PublicationState.RESULT_COMPLETED,
            engine="claude",
            cwd=str(tmp_path),
            claude_connection="inherit" if resume == "inherit" else None,
        )
    observed: dict[str, Any] = {}

    def launch(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        observed.update(env=kwargs["env"], settings=json.loads(argv[argv.index("--settings") + 1]))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(
        process_loop_cli_monitor, "run_cli_session", lambda argv, env, cwd, **_kwargs: launch(argv, env=env, cwd=cwd)
    )
    monkeypatch.setattr(lane, "cleanup_session", lambda _session, **_kwargs: {"retained": False})
    _pl_session.run_process_session(
        argparse.Namespace(resume=resume, no_update=True),
        tmp_path,
        "作業",
        dict(os.environ),
        orchestrator="claude",
        model="sonnet",
        effort="high",
        resume_pending=resume is not None,
    )
    assert observed["env"]["ANTHROPIC_API_KEY"] == "parent-test-key"
    assert observed["env"]["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert "apiKeyHelper" not in observed["settings"]
    assert "ANTHROPIC_API_KEY" not in observed["settings"]["env"]


@pytest.mark.parametrize("content", ["AWS_REGION=us-east-1", "# 認証未記入\nAWS_REGION=us-east-1\n"])
def test_invalid_env_file_warning_reaches_process_loop_stderr(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    config.save_mutable_settings({"claude_payg_env": content, "claude_payg_weekly_budget_usd": "unlimited"})
    observed: dict[str, Any] = {}

    def launch(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        observed.update(env=kwargs["env"])
        return subprocess.CompletedProcess(argv, 0)

    _run_claude_session(tmp_path, monkeypatch, launch)
    stderr = capsys.readouterr().err
    assert "claude_payg_env" in stderr
    assert "設定画面またはatk config set claude_payg_env" in stderr
    assert observed["env"]["CLAUDE_CODE_OAUTH_TOKEN"]


def test_payg_orchestrator_uses_api_only(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    observed, settings = _connection_launch(tmp_path, monkeypatch, "payg")
    assert "ANTHROPIC_API_KEY" not in observed["env"]
    assert not observed["env"].get("CLAUDE_CODE_OAUTH_TOKEN")
    assert observed["env"]["ANTHROPIC_BASE_URL"] == "https://api.example.test"
    assert "claude_payg_env" in settings["apiKeyHelper"]
    assert str(config_env.path()) in settings["apiKeyHelper"]
    assert "selected-test-key" not in str(observed["argv"])


def test_subscription_orchestrator_uses_subscription_only(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """API環境ファイルを適用せずサブスクリプションの認証を渡す。"""
    observed, settings = _connection_launch(tmp_path, monkeypatch, "subscription")
    assert observed["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "test-subscription"
    # 設定に無いhelperを空値で渡すと、Claude CodeがCode Modeを無効にする。
    assert "apiKeyHelper" not in settings
    assert "api.example.test" not in str(observed) + str(settings)


def test_subscription_orchestrator_drops_inherited_api_auth(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    observed, settings = _connection_launch(tmp_path, monkeypatch, "subscription")
    assert "ANTHROPIC_API_KEY" not in observed["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in observed["env"]
    assert "ANTHROPIC_API_KEY" not in settings["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in settings["env"]


def test_orchestrator_resume_reassesses_saved_connection(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.save_mutable_settings({"claude_payg_env": "ANTHROPIC_API_KEY=selected-key\n"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-subscription")
    session_registry.publish(
        "resume-api",
        state=session_registry.PublicationState.RESULT_COMPLETED,
        engine="claude",
        model="sonnet",
        effort="high",
        cwd=str(tmp_path),
        claude_api_env_file=str(config_settings.config_dir() / config_settings.CLAUDE_ENV_FILENAMES["payg"]),
        claude_connection="api",
        claude_role="orchestrator",
    )
    observed: list[dict[str, Any]] = []

    def probe(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        observed.append(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", probe)
    candidate = ("claude", "sonnet", "high")
    selected = _pl_session.select_available_orchestrator(
        [candidate],
        {**os.environ, _pl_env.PROCESS_LOOP_SESSION_ENV: "1"},
        tmp_path,
        resume_session_id="resume-api",
    )
    assert selected[:4] == (*candidate, None)
    assert selected[4] is not None and selected[4].kind == "subscription"
    assert "ANTHROPIC_API_KEY" not in observed[0]
    assert observed[0]["CLAUDE_CODE_OAUTH_TOKEN"] == "test-subscription"


@pytest.mark.parametrize("saved", [None, "subscription", "payg"])
@pytest.mark.parametrize(("budget", "spent"), [("0", 0), ("20", 5), ("20", 12), ("20", 20), ("unlimited", 99)])
@pytest.mark.parametrize("pressure", ["unknown", "sufficient", "imminent", "reached"])
def test_usage_pressure_and_budget_choose_the_same_connection_on_start_and_resume(
    tmp_path, monkeypatch, capsys, saved, budget, spent, pressure
):
    from agent_toolkit._common import payg_budget  # pylint: disable=import-outside-toplevel

    config.save_mutable_settings(
        {"claude_payg_env": "ANTHROPIC_API_KEY=fixture-only-credential\n", "claude_payg_weekly_budget_usd": budget}
    )
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda *_a, **_k: spent)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(config_resolution, "claude_cli_subscription_reason", lambda: pressure, raising=False)
    monkeypatch.setattr(usage_refresh, "claude_account_matches", lambda _connection, _env: True)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fixture-only-oauth")
    if saved is not None:
        session_registry.publish(
            "resume",
            state=session_registry.PublicationState.RESULT_COMPLETED,
            engine="claude",
            model="sonnet",
            effort="high",
            cwd=str(tmp_path),
            claude_connection=saved,
        )
    called = []

    def probe(_engine, _models, _env, _cwd, _candidate, context, **_kwargs):
        called.append(context.claude_connection.kind)
        return None

    monkeypatch.setattr(orchestrator, "_probe_candidate", probe)
    selected = _pl_session.select_available_orchestrator(
        [("claude", "sonnet", "high")], dict(os.environ), tmp_path, resume_session_id="resume" if saved else None
    )
    may_pay = budget == "unlimited" or (budget == "20" and spent < 20)
    expected = "payg" if may_pay and pressure in {"imminent", "reached"} else "subscription"
    assert selected[4] is not None and selected[4].kind == expected
    assert called == [expected]
    stderr = capsys.readouterr().err
    assert f"選択: {expected}" in stderr
    assert "fixture-only-" not in stderr


@pytest.mark.parametrize(
    ("running", "budget", "pressure", "expected"),
    [("subscription", "20", "imminent", "payg"), ("payg", "0", "reached", "subscription")],
)
def test_live_connection_change_delivers_safe_rotation_and_next_connection(
    tmp_path, monkeypatch, capsys, running, budget, pressure, expected
):
    config.save_mutable_settings(
        {"claude_payg_env": "ANTHROPIC_API_KEY=fixture-only-token\n", "claude_payg_weekly_budget_usd": budget}
    )
    monkeypatch.setattr(usage_refresh, "refresh_claude", lambda *_a: _subscription_usage())
    monkeypatch.setattr(config_resolution, "claude_cli_subscription_reason", lambda: pressure)
    monkeypatch.setattr(usage_refresh, "claude_account_matches", lambda _connection, _env: True)
    monkeypatch.setattr(process_loop_schedule, "_record_baseline", dict)
    monkeypatch.setattr(orchestrator, "_probe_candidate", lambda *_a, **_k: None)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fixture-only-oauth")
    env = dict(os.environ)
    process_loop_schedule.begin_segment(1000, supports_rotation=True, engine="claude")
    process_loop_connection.check_live_connection(
        1000, claude_connection.Connection(running), env, tmp_path, process_loop_connection.ProbeLifetime()
    )
    notice = process_loop_schedule.take_signal("active-conversation") or ""
    assert "新たな作業は始めず" in notice and "原子的な操作" in notice
    assert process_loop_schedule.take_signal("active-conversation") is None
    selected = _pl_session.select_available_orchestrator([("claude", "sonnet", "high")], env, tmp_path)
    assert selected[4] is not None and selected[4].kind == expected
    stderr = capsys.readouterr().err
    assert "接続を切替予定" in stderr and f"選択: {expected}" in stderr and "fixture-only-" not in stderr


def _subscription_usage() -> list[usage_observation.QuotaWindow]:
    now = time.time()
    return [usage_observation.QuotaWindow("claude", "fresh", "five_hour", 100, now + 3600, now, contract="pro")]


def test_live_switch_retries_payg_availability_but_ignores_shared_quota_on_failed_refresh(tmp_path, monkeypatch, capsys):
    config.save_mutable_settings(
        {"claude_payg_env": "ANTHROPIC_API_KEY=fixture-only-token\n", "claude_payg_weekly_budget_usd": "unlimited"}
    )
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fixture-only-oauth")
    monkeypatch.setattr(process_loop_schedule, "_record_baseline", dict)
    monkeypatch.setattr(config_resolution, "claude_cli_subscription_reason", lambda: "reached")
    monkeypatch.setattr(usage_refresh, "claude_account_matches", lambda _connection, _env: True)
    outcomes = iter((False, True))
    probes = []
    diagnostics = []
    monkeypatch.setattr(process_loop_log, "append", lambda event, **fields: diagnostics.append((event, fields)))
    monkeypatch.setattr(orchestrator, "claude_cli_payg_available", lambda *_a, **_kw: probes.append("payg") or next(outcomes))
    monkeypatch.setattr(orchestrator, "_probe_candidate", lambda *_a, **_kw: None)

    def failed_refresh(*_args):
        raise OSError("fixture-only-token")

    monkeypatch.setattr(usage_refresh, "refresh_claude", failed_refresh)
    env = dict(os.environ)
    probe = process_loop_connection.ProbeLifetime()
    segment = 1000.0
    process_loop_schedule.begin_segment(segment, supports_rotation=True, engine="claude")
    clock = 10.0
    monkeypatch.setattr(time, "monotonic", lambda: clock)

    def check():
        process_loop_connection.check_live_connection(
            segment, claude_connection.Connection("subscription"), env, tmp_path, probe
        )

    check()
    assert not probes and process_loop_schedule.take_signal("active-conversation") is None
    assert diagnostics == [("claude_connection_refresh_failed", {"error": "OSError"})]
    monkeypatch.setattr(usage_refresh, "refresh_claude", lambda *_a: _subscription_usage())
    check()
    clock += process_loop_schedule.PAYG_PROBE_INTERVAL_SECONDS - 1
    check()
    assert probes == ["payg"] and process_loop_schedule.take_signal("active-conversation") is None
    clock += 1
    check()
    assert probes == ["payg", "payg"] and process_loop_schedule.take_signal("active-conversation")
    selected = _pl_session.select_available_orchestrator([("claude", "sonnet", "high")], env, tmp_path)
    assert selected[4] is not None and selected[4].kind == "payg"
    assert "fixture-only-" not in capsys.readouterr().err


@pytest.mark.parametrize("account_matches", [True, False])
def test_unavailable_payg_or_mismatched_account_uses_subscription(tmp_path, monkeypatch, capsys, account_matches):
    config.save_mutable_settings(
        {"claude_payg_env": "ANTHROPIC_API_KEY=fixture-payg-secret\n", "claude_payg_weekly_budget_usd": "unlimited"}
    )
    monkeypatch.setattr(config_resolution, "claude_cli_subscription_reason", lambda: "imminent")
    monkeypatch.setattr(usage_refresh, "claude_account_matches", lambda _connection, _env: account_matches)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fixture-subscription")
    attempted = []

    def probe(_engine, _models, _env, _cwd, _candidate, context, **_options):
        kind = context.claude_connection.kind
        attempted.append(kind)
        return (None, ("claude", 1, "fixture connection failure")) if kind == "payg" else None

    monkeypatch.setattr(orchestrator, "_probe_candidate", probe)
    result = _pl_session.select_available_orchestrator([("claude", "sonnet", "high")], dict(os.environ), tmp_path)
    assert result[4] is not None and result[4].kind == "subscription"
    assert attempted == (["payg", "subscription"] if account_matches else ["subscription"])
    err = capsys.readouterr().err
    assert ("除外: payg（可用性判定に失敗）" in err) is account_matches
    assert "fixture-payg-secret" not in err


def test_codex_orchestrator_probe_start_and_resume_use_selected_provider(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """可用性判定・本起動・再開の起動引数へ同じproviderを渡し、判定へ`config.toml`の定義も渡す。"""
    env = _configure_codex_orchestrator(monkeypatch, tmp_path, "subscription,payg")
    probes = _codex_probes(monkeypatch, chatgpt=False)
    candidate = ("codex", "gpt-5.6-sol", "medium")
    selected = _pl_session.select_available_orchestrator([candidate], env, tmp_path)

    assert selected == (*candidate, "my-payg", None)
    assert "codex_payg_provider openai" in capsys.readouterr().err
    assert len(probes) == 1 and "--ignore-user-config" in probes[0]
    assert _provider_option(probes[0]) == "my-payg"
    assert any(item.startswith("model_providers.my-payg={") and "payg.example.test" in item for item in probes[0])
    for resume_pending, resume in ((False, None), (True, "orchestrator-thread")):
        argv, _, _ = process_loop_session_argv.build_session_argv(  # pylint: disable=protected-access  # noqa: SLF001
            argparse.Namespace(resume=resume),
            "作業",
            dict(env),
            orchestrator="codex",
            model="gpt-5.6-sol",
            effort="medium",
            resume_pending=resume_pending,
            cwd=tmp_path,
            codex_provider="my-payg",
        )
        assert (argv[1] == "resume") is resume_pending
        assert _provider_option(argv) == "my-payg"


def test_codex_orchestrator_session_record_keeps_provider(tmp_path: pathlib.Path) -> None:
    env = {**os.environ, _pl_env.PROCESS_LOOP_SESSION_ID_ENV: "orchestrator-thread", "CODEX_HOME": str(tmp_path)}
    release = tmp_path / "provider.release"

    def published(_identifier: str) -> None:
        release.touch()

    result = _ORIGINAL_CODEX_SESSION(
        [sys.executable, "-c", late_descendant.held_source(release)],
        env,
        tmp_path,
        orchestrator="codex",
        model="gpt-5.6-sol",
        effort="medium",
        codex_provider="my-payg",
        on_session_started=published,
    )
    assert result.returncode == 0
    info = session_registry.resolve("orchestrator-thread").resume_info
    assert info is not None and info.codex_model_provider == "my-payg"
    assert info.codex_subscription_provider is None


@pytest.mark.parametrize(("order", "expected"), [("subscription,payg", "my-payg"), ("subscription", "openai")])
def test_codex_orchestrator_resume_keeps_saved_provider_until_removed_from_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str, expected: str
) -> None:
    env = _configure_codex_orchestrator(monkeypatch, tmp_path, order)
    probes = _codex_probes(monkeypatch, chatgpt=True)
    session_registry.publish(
        "orchestrator-thread",
        state=session_registry.PublicationState.RESULT_COMPLETED,
        engine="codex",
        model="gpt-5.6-sol",
        effort="medium",
        cwd=str(tmp_path),
        model_type="orchestrate",
        codex_model_provider="my-payg",
    )
    selected = _pl_session.select_available_orchestrator(
        [("codex", "other-model", "high")], env, tmp_path, resume_session_id="orchestrator-thread"
    )
    assert selected == ("codex", "gpt-5.6-sol", "medium", expected, None)
    assert [_provider_option(argv) for argv in probes] == [expected]


@pytest.mark.parametrize("resume", [False, True])
def test_limited_claude_probe_selects_next_connection_for_same_session_launch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    from agent_toolkit._atk import config_resolution  # pylint: disable=import-outside-toplevel

    config.save_mutable_settings({"claude_payg_env": "ANTHROPIC_API_KEY=selected-test-key\n"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "100")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setattr(config_resolution, "payg_has_sufficient_remaining", lambda _engine, **_kwargs: False)
    if resume:
        session_registry.publish(
            "saved-claude",
            state=session_registry.PublicationState.RESULT_COMPLETED,
            engine="claude",
            cwd=str(tmp_path),
            model="sonnet",
            effort="high",
            claude_connection="subscription",
            claude_role="orchestrator",
        )
    probes: list[str] = []
    launched: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--no-session-persistence" in argv:
            if kwargs["env"].get("CLAUDE_CODE_OAUTH_TOKEN"):
                probes.append("subscription")
                event = {
                    "type": "rate_limit_event",
                    "rate_limit_info": {
                        "status": "rejected",
                        "rateLimitType": "five_hour",
                        "resetsAt": int(time.time()) + 3600,
                    },
                }
                return subprocess.CompletedProcess(argv, 1, json.dumps(event), "")
            probes.append("payg")
            assert kwargs["env"]["ANTHROPIC_API_KEY"] == "selected-test-key"
            return subprocess.CompletedProcess(argv, 0, "OK", "")
        launched.append(argv)
        assert not kwargs["env"].get("CLAUDE_CODE_OAUTH_TOKEN")
        raw = argv[argv.index("--settings") + 1]
        settings = json.loads(pathlib.Path(raw).read_text(encoding="utf-8"))
        assert "claude_payg_env" in settings["apiKeyHelper"]
        assert str(config_env.path()) in settings["apiKeyHelper"]
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    env = dict(os.environ)
    engine, model, effort, provider, connection = _pl_session.select_available_orchestrator(
        [("claude", "sonnet", "high")],
        env,
        tmp_path,
        resume_session_id="saved-claude" if resume else None,
    )
    assert probes == ["subscription", "payg"]
    assert connection is not None and connection.kind == "payg"
    assert _pl_session.run_process_session(
        argparse.Namespace(resume="saved-claude" if resume else None),
        tmp_path,
        "続行する",
        env,
        orchestrator=engine,
        model=model,
        effort=effort,
        resume_pending=resume,
        codex_provider=provider,
        claude_connection=connection,
    )
    assert len(launched) == 1
    if resume:
        assert "--resume=saved-claude" in launched[0]
    assert env.get("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD") == "100"


@pytest.mark.parametrize("binary", [False, True])
def test_timed_out_claude_probe_reports_weekly_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], binary: bool
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_USAGE_LIMIT_WAIT", "five-hour")

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        event = json.dumps(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {"status": "rejected", "rateLimitType": "seven_day", "resetsAt": 2000000000},
            }
        )
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=event.encode() if binary else event)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit):
        _pl_session.select_available_orchestrator([("claude", "sonnet", "high")], dict(os.environ), tmp_path)
    captured = capsys.readouterr()
    diagnostic = captured.out + captured.err
    assert "seven_day" in diagnostic
    assert f"解除予定: {display_time.format_display_time(2000000000.0)}" in diagnostic


@pytest.mark.parametrize("chatgpt", [False, True])
def test_cli_subscription_never_probes_payg_or_unclassified_cli(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, chatgpt: bool
) -> None:
    env = _configure_codex_orchestrator(monkeypatch, tmp_path, "subscription,payg")
    env["OPENAI_API_KEY"] = "parent-api-key"
    probes = _codex_probes(monkeypatch, chatgpt=chatgpt)
    codex = ("codex", "gpt-5.6-sol", "medium")
    candidates = [("agy", "test", "medium"), codex]
    if not chatgpt:
        with pytest.raises(SystemExit) as error:
            _pl_session.select_available_orchestrator(candidates, env, tmp_path, subscription_only=True)
        assert error.value.code == 1
        assert probes == []
        return

    assert _pl_session.select_available_orchestrator(candidates, env, tmp_path, subscription_only=True) == (
        *codex,
        "openai",
        None,
    )
    assert [_provider_option(argv) for argv in probes] == ["openai"]
    argv, _, _ = process_loop_session_argv.build_session_argv(
        argparse.Namespace(resume=None, cli_subscription=True),
        "巡回",
        env,
        orchestrator=codex[0],
        model=codex[1],
        effort=codex[2],
        resume_pending=False,
        cwd=tmp_path,
        codex_provider="openai",
    )
    assert _provider_option(argv) == "openai"
    assert "OPENAI_API_KEY" not in env


@pytest.mark.parametrize("resume", ["previous-payg", "unregistered"])
def test_cli_subscription_rejects_resume_without_subscription_record(tmp_path: pathlib.Path, resume: str) -> None:
    session_registry.publish(
        "previous-payg",
        state=session_registry.PublicationState.RESULT_COMPLETED,
        engine="codex",
        model="gpt-5.6-sol",
        effort="medium",
        cwd=str(tmp_path),
        codex_model_provider="openai",
    )
    with pytest.raises(ValueError, match="--cli-subscription"):
        _pl_session.select_available_orchestrator([], {}, tmp_path, resume_session_id=resume, subscription_only=True)
