import json
import os
import pathlib
import stat
import subprocess
import sys
import types
from typing import Literal

import pytest

from agent_toolkit._atk import claude_connection, claude_usage_refresh, orchestrator
from agent_toolkit._common import claude_usage_limit, codex_usage_limit, mcp_environment, process_tree
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing.config_support import observe_stopping_subscriptions


@pytest.fixture(autouse=True)
def _subscriptions() -> None:
    observe_stopping_subscriptions()


@pytest.mark.parametrize("claude_first", [False, True])
def test_no_claude_connection_still_probes_configured_codex(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, claude_first: bool
) -> None:
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *args, **kwargs: claude_connection.Candidates((), ("subscription: 認証がありません",), role="orchestrator"),
    )
    attempts: list[str] = []

    def probe(engine: str, *_args: object, **_kwargs: object) -> None:
        attempts.append(engine)

    monkeypatch.setattr(orchestrator, "_probe_candidate", probe)
    claude = ("claude", "opus", "medium")
    codex = ("codex", "gpt-6.2-sol", "medium")
    diagnostics: list[str] = []
    context = orchestrator.ProbeContext("test", "OK", notify=lambda message, _next: diagnostics.append(message))
    ordered = [claude, codex] if claude_first else [codex, claude]

    assert orchestrator.select_available(ordered, {}, tmp_path, context) == codex
    assert attempts == ["codex"]
    assert any("subscription: 認証がありません" in message for message in diagnostics)

    with pytest.raises(orchestrator.NoAvailableCandidateError, match="Claude接続候補がありません"):
        orchestrator.select_available([claude], {}, tmp_path, context)
    assert attempts == ["codex"]


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_probe_usage_limit_preserves_unicode_json(monkeypatch: pytest.MonkeyPatch, engine: str) -> None:
    thread_id = "01234567-89ab-cdef-0123-456789abcdef"
    event = (
        {"type": "thread.started", "thread_id": thread_id}
        if engine == "codex"
        else {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour"}}
    )
    event["note"] = "前\u2028中\u2029後\u0085末"

    def from_thread(
        selected: str | None, *, codex_home: pathlib.Path | None = None, **_kwargs: object
    ) -> codex_usage_limit.UsageLimitState:
        assert selected == thread_id
        assert codex_home is not None
        return codex_usage_limit.UsageLimitState(1234, "five_hour")

    monkeypatch.setattr(codex_usage_limit, "from_thread", from_thread)
    result = subprocess.CompletedProcess([], 1, stdout=json.dumps(event, ensure_ascii=False) + "\n")
    actual = orchestrator._probe_usage_limit(engine, result, {})
    expected = (
        codex_usage_limit.UsageLimitState(1234, "five_hour")
        if engine == "codex"
        else claude_usage_limit.UsageLimitState("rejected", "five_hour", None)
    )
    assert actual == expected


def test_child_env_strips_conversation_context_and_preserves_explicit_session_values(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in mcp_environment._NON_INHERITABLE_NAMES:
        monkeypatch.setenv(name.upper(), "parent")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "test-token")
    monkeypatch.setenv("DROP_SETTING", "remove")
    environment = orchestrator.child_env(drop=("DROP_SETTING",))
    assert not {name.casefold() for name in environment} & mcp_environment._NON_INHERITABLE_NAMES
    assert environment["ANTHROPIC_AUTH_TOKEN"] == "test-token"
    assert "DROP_SETTING" not in environment
    environment["AGENT_TOOLKIT_DELEGATED_SESSION"] = "1"
    session = orchestrator.session_env(environment, "claude")
    assert session["AGENT_TOOLKIT_DELEGATED_SESSION"] == "1"
    assert session["CLAUDE_CODE_RETRY_WATCHDOG"] == "1"


@pytest.mark.parametrize(("engine", "expected"), [("agy", "1"), ("claude", None), ("codex", None)])
@pytest.mark.parametrize("parent", [None, "claude"])
def test_session_env_marks_only_agy_as_agent(
    monkeypatch: pytest.MonkeyPatch, engine: str, expected: str | None, parent: str | None
) -> None:
    if parent is None:
        monkeypatch.delenv("AI_AGENT", raising=False)
    else:
        monkeypatch.setenv("AI_AGENT", parent)
    assert orchestrator.session_env(orchestrator.child_env(), engine).get("AI_AGENT") == expected


@pytest.mark.parametrize(
    ("engine", "platform", "expected"),
    [("agy", "nt", "true"), ("agy", "posix", None), ("claude", "nt", None), ("codex", "nt", None)],
)
def test_session_env_disables_agy_auto_update_only_on_windows(engine: str, platform: str, expected: str | None) -> None:
    environment = orchestrator.session_env({"PATH": "/bin"}, engine, platform=platform)
    assert environment.get("AGY_CLI_DISABLE_AUTO_UPDATE") == expected


@pytest.mark.parametrize("mode", ["fallback", "retry", "failure", "earliest"])
def test_codex_probe_fallback_and_all_candidates_retry(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    limit_policies.use(monkeypatch, "codex", wait="always")
    binary = tmp_path / "codex"
    calls = tmp_path / "calls"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "assert '--json' in sys.argv\n"
        "assert sys.argv[sys.argv.index('--model') + 1] == 'gpt-6-luna'\n"
        "calls = pathlib.Path(os.environ['PROBE_CALLS'])\n"
        "previous = calls.read_text().splitlines() if calls.exists() else []\n"
        "model = ['first', 'second', 'first'][len(previous)]\n"
        "calls.write_text('\\n'.join([*previous, model]))\n"
        "mode = os.environ['PROBE_MODE']\n"
        "if len(previous) >= 2 or mode == 'fallback' and model == 'second': sys.exit(0)\n"
        "if mode == 'failure' or model == 'second' and mode != 'earliest': sys.exit(7)\n"
        "thread = '01234567-89ab-cdef-0123-456789abcdef'\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': thread}))\n"
        "directory = pathlib.Path(os.environ['CODEX_HOME']) / 'sessions/2026/10/16'\n"
        "directory.mkdir(parents=True, exist_ok=True)\n"
        "events = [\n"
        " {'type': 'event_msg', 'payload': {'type': 'token_count', 'rate_limits': {'primary': {\n"
        "  'used_percent': 100, 'resets_at': 1010 if model == 'first' else 1005}}}},\n"
        " {'type': 'event_msg', 'payload': {'type': 'task_complete', 'error': {'codex_error_info': 'usage_limit_exceeded'}}}\n"
        "]\n"
        "(directory / ('rollout-test-' + thread + '.jsonl')).write_text('\\n'.join(json.dumps(e) for e in events))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    env = {
        **os.environ,
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "PROBE_CALLS": str(calls),
        "PROBE_MODE": mode,
        "CODEX_HOME": str(tmp_path / "codex-home"),
    }
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_FAST_MODEL", "codex:gpt-6-luna/medium,claude:haiku/medium")
    sleeps: list[float] = []
    monkeypatch.setattr(orchestrator, "time", types.SimpleNamespace(time=lambda: 1000, sleep=sleeps.append))
    candidates = [("codex", "first", "high"), ("codex", "second", "low")]
    context = orchestrator.ProbeContext(title="test", prompt="OK")
    if mode == "failure":
        with pytest.raises(orchestrator.NoAvailableCandidateError) as exc:
            orchestrator.select_available(candidates, env, tmp_path, context)
        assert exc.value.returncode == 7
        assert calls.read_text().splitlines() == ["first", "second"]
        assert not sleeps
    else:
        selected = orchestrator.select_available(candidates, env, tmp_path, context)
        assert selected == candidates[1 if mode == "fallback" else 0]
        assert calls.read_text().splitlines() == (["first", "second"] if mode == "fallback" else ["first", "second", "first"])
        assert sleeps == ([] if mode == "fallback" else [5 if mode == "earliest" else 10])


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_probe_uses_low_tier_model_and_lightweight_startup(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    binary = tmp_path / engine
    argv_file = tmp_path / "argv.json"
    binary.write_text(
        f"#!{sys.executable}\nimport json, pathlib, sys\n"
        f"pathlib.Path({str(argv_file)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        f"if {engine!r} == 'codex' and '--skip-git-repo-check' not in sys.argv: sys.exit(1)\n",
        encoding="utf-8",
    )
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_FAST_MODEL", "claude:haiku/medium")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_FAST_MODEL", "codex:gpt-6-luna/medium,claude:haiku/medium")
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"], "CODEX_HOME": str(tmp_path / "home")}
    candidate = (engine, "opus[1m]" if engine == "claude" else "gpt-6.1-sol", "high")
    context = orchestrator.ProbeContext(title="test", prompt="可用性の確認")

    assert not (tmp_path / ".git").exists()
    assert orchestrator.select_available([candidate], env, tmp_path, context) == candidate

    argv = json.loads(argv_file.read_text(encoding="utf-8"))
    if engine == "claude":
        assert argv[argv.index("--model") + 1] == "haiku"
        assert argv[argv.index("--effort") + 1] == "low"
        for flag in ("--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands"):
            assert flag in argv
        assert argv[argv.index("--setting-sources") + 1] == ""
        assert argv[argv.index("--tools") + 1] == ""
        assert "--system-prompt" in argv and "--bare" not in argv
        assert argv[-2:] == ["--", "可用性の確認"]
    else:
        assert argv[argv.index("--model") + 1] == "gpt-6-luna"
        assert "model_reasoning_effort=low" in argv
        assert "--ignore-user-config" in argv and "--ignore-rules" in argv
        assert "--skip-git-repo-check" in argv
        assert argv[-1] == "可用性の確認"


@pytest.mark.parametrize(
    ("role", "limited", "expected"),
    [
        ("orchestrate", set(), ("claude", "subscription")),
        ("orchestrate", {("claude", "subscription")}, ("codex", "openai")),
        ("orchestrate", {("claude", "subscription"), ("codex", "openai")}, ("claude", "payg")),
        ("orchestrate", {("claude", "subscription"), ("codex", "openai"), ("claude", "payg")}, ("codex", "my-payg")),
        ("cli", {("claude", "subscription")}, ("claude", "payg")),
    ],
)
def test_select_available_with_provider_prefers_subscription_then_payg_for_orchestrate_and_claude_first_for_cli(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    role: Literal["cli", "orchestrate"],
    limited: set[tuple[str, str]],
    expected: tuple[str, str],
) -> None:
    from agent_toolkit._atk import claude_connection, codex_connection

    def fake_probe(engine, _probe_models, _env, _cwd, _candidate, context, *, codex_provider=None):
        kind = context.claude_connection.kind if engine == "claude" and context.claude_connection else codex_provider
        return (None, (engine, 1, "limit")) if (engine, kind) in limited else None

    sub = claude_connection.Connection(kind="subscription")
    payg = claude_connection.Connection(kind="payg")

    def fake_claude_candidates(_role, env=None, *, cli=False, payg_mode="all", orchestrator_prefer_payg=None):
        del env, cli, orchestrator_prefer_payg
        if payg_mode == "exclude":
            return claude_connection.Candidates(connections=(sub,))
        if payg_mode == "only":
            return claude_connection.Candidates(connections=(payg,))
        return claude_connection.Candidates(connections=(sub, payg))

    def fake_codex_providers(_env, *, role="orchestrate", payg_mode="all"):
        del role
        if payg_mode == "exclude":
            return (("subscription", "openai"),), ()
        if payg_mode == "only":
            return (("payg", "my-payg"),), ()
        return (("subscription", "openai"), ("payg", "my-payg")), ()

    monkeypatch.setattr(orchestrator, "_probe_candidate", fake_probe)
    monkeypatch.setattr(claude_connection, "candidates", fake_claude_candidates)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setattr(orchestrator.config_resolution, "claude_cli_subscription_reason", lambda: "sufficient")
    monkeypatch.setattr(codex_connection, "managed", lambda: True)
    monkeypatch.setattr(codex_connection, "orchestrator_providers", fake_codex_providers)

    candidates = [("claude", "opus[1m]", "high"), ("codex", "sol", "high")]
    engine, _model, _effort, provider, connection = orchestrator.select_available_with_provider(
        candidates, {}, tmp_path, orchestrator.ProbeContext(title="t", prompt="p", role=role)
    )
    assert (engine, connection.kind if connection else provider) == expected


def test_an_account_check_that_cannot_stop_its_child_leaves_the_reason_unknown(monkeypatch):
    def unreclaimed(*_args):
        raise process_tree.ReclaimError(["残った子"], [], context="試験")

    monkeypatch.setattr(orchestrator.config_resolution, "claude_cli_subscription_reason", lambda: "reached")
    monkeypatch.setattr(
        claude_connection, "configured_connection", lambda kind, **_options: claude_connection.Connection(kind=kind)
    )
    monkeypatch.setattr(claude_usage_refresh, "claude_account_matches", unreclaimed)
    assert orchestrator._claude_cli_reason({}) == "unknown"


@pytest.mark.parametrize("failed,expected", [(False, "payg"), (True, "subscription")])
@pytest.mark.parametrize("after_failure", [False, True])
def test_deadline_can_move_paid_candidate_ahead_of_subscription(tmp_path, monkeypatch, failed, expected, after_failure):
    from agent_toolkit._atk import claude_connection

    candidate = ("claude", "opus[1m]", "high")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setattr(
        orchestrator.config_resolution, "prefer_metered", lambda role, item: role == "orchestrate" and item == candidate
    )
    monkeypatch.setattr(orchestrator._codex_connection, "managed", lambda: False)

    def choices(_role, **options):
        kind = "payg" if options["payg_mode"] == "only" else "subscription"
        return claude_connection.Candidates(connections=(claude_connection.Connection(kind),))

    def probe(engine, _models, _env, _cwd, _candidate, context, **_kwargs):
        if "/medium" in _candidate or failed and context.claude_connection.kind == "payg":
            return None, (engine, 1, "unavailable")
        return None

    monkeypatch.setattr(claude_connection, "candidates", choices)
    monkeypatch.setattr(orchestrator, "_probe_candidate", probe)
    candidates = [("claude", "opus[1m]", "medium"), candidate] if after_failure else [candidate]
    result = orchestrator.select_available_with_provider(candidates, {}, tmp_path, orchestrator.ProbeContext("t", "p"))
    assert result[-1] is not None and result[-1].kind == expected


@pytest.mark.parametrize("role", ["cli", "orchestrate"])
@pytest.mark.parametrize("fallback", [True, False])
def test_missing_credit_cap_skips_probe_and_selects_only_safe_alternative(tmp_path, monkeypatch, role, fallback):
    from agent_toolkit._common import usage_settings

    calls = []

    def probe(engine, *_args, codex_provider=None):
        calls.append((engine, codex_provider))
        return None

    monkeypatch.setattr(orchestrator, "_probe_candidate", probe)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PERMITTED", "false")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_PERMITTED", "false")
    usage_settings.record_metadata(
        "codex", {"individual_limit": None, "credits": {"hasCredits": False, "unlimited": False, "balance": "0"}}
    )
    choices = [("codex", "preferred", "medium"), ("claude", "opus", "medium")]
    context = orchestrator.ProbeContext("t", "p", role=role)
    if fallback:
        assert orchestrator.select_available_with_provider(choices, {}, tmp_path, context)[0] == "claude"
        assert calls == [("claude", None)]
    else:
        usage_settings.record_metadata("claude", {"extra_usage_enabled": None})
        with pytest.raises(orchestrator.NoAvailableCandidateError):
            orchestrator.select_available_with_provider(choices, {}, tmp_path, context)
        assert not calls
