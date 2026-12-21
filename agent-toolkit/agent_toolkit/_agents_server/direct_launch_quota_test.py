from __future__ import annotations

import subprocess
import time

import pytest

from agent_toolkit._agents_server import backends, codex_weekly_reserve, direct_launch_quota, launch_admission
from agent_toolkit._atk import claude_connection, codex_connection, config, usage_refresh
from agent_toolkit._common import codex_reserve, usage_settings

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _record_claude_blocked(monkeypatch: pytest.MonkeyPatch, now: int = 2_000_000_000) -> None:
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)
    monkeypatch.setattr(time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": "direct-test", "contract": "max"})
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [
                    {"kind": "session", "percent": 10.0, "resets_at": now + 3600},
                    {"kind": "weekly_all", "percent": 100.0, "resets_at": now + 86400},
                ]
            }
        },
        contract="max",
    )


@pytest.mark.usefixtures("subscription_only_backend")
def test_claude_block_uses_the_agents_server_judgement(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_blocked(monkeypatch)
    with pytest.raises(backends.StartCandidateUnavailable):
        launch_admission.check_claude_quota("delegate", new_work=True)

    reason = direct_launch_quota.blocked_reason("claude", env={})

    assert reason is not None
    assert "Claudeの週の利用枠の保護により" in reason
    assert "次の操作:" in reason
    assert "claude_quota_override" not in reason


def test_claude_unobserved_quota_allows_launch() -> None:
    assert direct_launch_quota.blocked_reason("claude", env={}) is None


def test_claude_direct_launch_blocks_even_when_credits_lead_delegation_order(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_blocked(monkeypatch)
    config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-test\n"})
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_args, **_kwargs: True)

    launch_admission.check_claude_quota("delegate", new_work=True)
    reason = direct_launch_quota.blocked_reason("claude", env={})
    assert reason is not None
    assert "Claudeの週の利用枠の保護により" in reason
    assert direct_launch_quota.blocked_reason("claude", env={"ANTHROPIC_API_KEY": "direct-api-key"}) is None


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize(
    ("caller", "finishing", "blocked"),
    [("orchestrator", False, True), ("orchestrator", True, False), ("lane", False, False), ("main", False, False)],
)
def test_claude_direct_launch_paces_only_new_process_loop_work(
    monkeypatch: pytest.MonkeyPatch, caller: str, finishing: bool, blocked: bool
) -> None:
    """起動元の会話（環境変数）がオーケストレーターの、仕上げでない起動だけを止める。  pyfltr: allow-comment

    レーンの担当などの起動は申告（`finishing`）がなくても止めない。変更前はレーンの担当の起動も止めていた。
    """
    from agent_toolkit._agents_server import managed_interrupt

    now = 2_000_000_000
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)
    monkeypatch.setattr(time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": "direct-test", "contract": "max"})
    # 週の半分の経過で使用率60%は、経過の割合を超えている。  pyfltr: allow-comment
    weekly = {"kind": "weekly_all", "percent": 60.0, "resets_at": now + 7 * 86400 // 2}
    usage_refresh.record_claude_report({"rate_limits": {"limits": [weekly]}}, contract="max")
    monkeypatch.setattr(managed_interrupt, "launched_by_supervisor", lambda session_id, **_kwargs: session_id == "orchestrator")
    reason = direct_launch_quota.blocked_reason("claude", env={"CLAUDE_CODE_SESSION_ID": caller}, finishing=finishing)
    assert (reason is not None) is blocked


def test_codex_reserve_block_shows_reason_and_next_action(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str | None] = []

    async def reached(model_type: str | None, *, direct: bool = False) -> None:
        assert direct
        calls.append(model_type)
        raise backends.StartCandidateUnavailable(
            "Codexの週次枠の取り置き（合成）", next_action=codex_weekly_reserve.NEXT_ACTION, scope="launch_engine"
        )

    monkeypatch.setattr(codex_connection, "api_key_login", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(codex_weekly_reserve, "check_start", reached)

    reason = direct_launch_quota.blocked_reason("codex", env={})

    assert calls == ["delegate"]
    assert reason == f"Codexの週次枠の取り置き（合成）\n次の操作: {codex_weekly_reserve.NEXT_ACTION}"


def _setup_codex_credits_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_connection, "managed", lambda: True)
    monkeypatch.setattr(
        codex_connection,
        "provider_entries",
        lambda _role, **_kwargs: (("credits", "credits-provider"), ("subscription", "sub-provider")),
    )
    reached = codex_reserve.Reserve(
        plan="plus",
        used_percent=95.0,
        threshold=90.0,
        resets_at=2_000_086_400,
        observed_at=2_000_000_000,
    )

    async def no_refresh(*, reserve_only: bool = False) -> None:
        del reserve_only

    monkeypatch.setattr(codex_weekly_reserve, "_observed", lambda: (True, reached))
    monkeypatch.setattr(codex_weekly_reserve, "refresh_stale", no_refresh)


def test_codex_direct_launch_blocks_when_credits_lead_and_allows_api_key_login(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_codex_credits_blocked(monkeypatch)
    monkeypatch.setattr(codex_connection, "_login_status", lambda *_args, **_kwargs: "Logged in using ChatGPT")
    reason = direct_launch_quota.blocked_reason("codex", env={})
    assert reason is not None
    assert "Codexの週の利用枠" in reason

    monkeypatch.setattr(codex_connection, "_login_status", lambda *_args, **_kwargs: "Logged in using an API key")
    assert direct_launch_quota.blocked_reason("codex", env={}) is None


@pytest.mark.parametrize("error", [OSError("codex not found"), subprocess.TimeoutExpired(["codex"], 5)])
def test_codex_direct_launch_blocks_when_login_status_fails_or_times_out(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    _setup_codex_credits_blocked(monkeypatch)

    def fail_run(*_args: object, **_kwargs: object) -> object:
        raise error

    monkeypatch.setattr(codex_connection.subprocess, "run", fail_run)
    reason = direct_launch_quota.blocked_reason("codex", env={})
    assert reason is not None
    assert "Codexの週の利用枠" in reason


def test_unknown_engine_is_rejected() -> None:
    with pytest.raises(ValueError, match="未対応のengine"):
        direct_launch_quota.blocked_reason("other")
