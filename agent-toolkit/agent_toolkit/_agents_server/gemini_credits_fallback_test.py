from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import os
import pathlib
import stat
import sys
import time
from collections.abc import AsyncGenerator, Generator
from typing import Any

import pytest

from agent_toolkit._agents_server import gemini, manager_types, session_errors, session_handoff, state
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import candidate_exclusions, config_resolution, config_settings, usage_control, usage_materials
from agent_toolkit._common import (
    antigravity_cli,
    connection_limit,
    model_catalog,
    stop_reasons,
    storage_locations,
    usage_observation,
)
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _install_backend
from agent_toolkit._testing.config_support import _isolate_platformdirs

__all__ = ["_isolate_platformdirs"]

_GEMINI = ("agy", "gemini-4-neon", "medium")
_CLAUDE = ("agy", "claude-sonnet-5-5", "medium")
_KEY = "dummy-credits"
# 特典の残高が無い時は、実機（2026-12-16のACPログ）と同じ`Error 402`の警告文を`end_turn`で返す。
# pyfltr: allow-comment(外部制約)
_DEPLETED_NOTICE = (
    "⚠ agent executor error: generating and executing: Error 402, Message: Your prepayment credits are depleted. "
    "Please go to AI Studio to manage your project and billing. Status: RESOURCE_EXHAUSTED"
)
_FAKE_AGY = """#!{python}
import json
import os
import sys
import time

if sys.argv[1:] != ["acp", "--dangerously-skip-permissions"]:
    print("Usage: agy acp [flags]")
    sys.exit(1)
api = False
identifier = "conv-" + str(os.getpid())
methods = [{{"id": "oauth-personal"}}, {{"id": "gemini-api-key"}}]
replies = {{"initialize": {{"protocolVersion": 1, "authMethods": methods}}, "session/new": {{"sessionId": identifier}}}}
for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "authenticate":
        api = request["params"] == {{"methodId": "gemini-api-key"}}
    if request["method"] == "session/new":
        with open({ledger!r}, "a", encoding="utf-8") as ledger:
            record = {{"api": api, "key": os.environ.get("GEMINI_API_KEY"), "argv": sys.argv[1:]}}
            ledger.write(json.dumps(record) + "\\n")
    if request["method"] == "session/prompt":
        exhausted = os.path.isfile({ledger!r} + ".exhausted")
        depleted = os.path.isfile({ledger!r} + ".depleted")
        text = "\\n⚠ Weekly quota reached. Resets in 120h0m0s.\\n" if exhausted and not api else "状態: completed"
        while os.path.isfile({ledger!r} + ".held"):
            time.sleep(0.01)
        if depleted and api:
            text = {depleted_notice!r}
        chunk = {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": text}}}}
        notice = {{"method": "session/update", "params": {{"sessionId": identifier, "update": chunk}}}}
        print(json.dumps({{"jsonrpc": "2.0", **notice}}), flush=True)
        reply = {{"stopReason": "end_turn"}}
    else:
        reply = replies.get(request["method"], {{}})
    print(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "result": reply}}), flush=True)
"""


class _Agy:
    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ledger = tmp_path / "ledger.jsonl"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "agy"
        fake.write_text(
            _FAKE_AGY.format(python=sys.executable, ledger=str(self.ledger), depleted_notice=_DEPLETED_NOTICE), encoding="utf-8"
        )
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(tmp_path / "agy-home"))
        monkeypatch.setattr(storage_locations, "process_home", lambda: tmp_path)
        monkeypatch.setattr(model_catalog, "cached", lambda _scope: {_GEMINI[1]: ["medium"], _CLAUDE[1]: ["medium"]})
        monkeypatch.setattr(asyncio, "create_subprocess_exec", asyncio.subprocess.create_subprocess_exec)
        monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 10.0)
        for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            monkeypatch.delenv(name, raising=False)

    def exhaust_subscription(self) -> None:
        pathlib.Path(str(self.ledger) + ".exhausted").touch()

    def deplete_credits(self) -> None:
        pathlib.Path(str(self.ledger) + ".depleted").touch()

    @contextlib.contextmanager
    def held_reply(self) -> Generator[None]:
        path = pathlib.Path(str(self.ledger) + ".held")
        path.touch()
        try:
            yield
        finally:
            path.unlink()

    def launches(self) -> list[dict[str, Any]]:
        if not self.ledger.exists():
            return []
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]


def _observe_gemini_exhausted(resets_at: float) -> None:
    now = time.time()
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "agy",
                antigravity_cli.USAGE_ACCOUNT,
                "gemini-weekly",
                100.0,
                resets_at,
                now,
                duration_seconds=604_800.0,
                group=f"{_GEMINI[1]},{_CLAUDE[1]}",
                limit_name="Gemini and Claude models",
            )
        ],
    )


def _record_exhausted(candidate: tuple[str, str, str], resets_at: float) -> None:
    until = datetime.datetime.fromtimestamp(resets_at, datetime.UTC)
    stop_reasons.record(
        "execute",
        "delegate",
        candidate,
        antigravity_cli.describe_quota("Weekly quota reached. Resets in 120h0m0s.", until),
        now=datetime.datetime.now(datetime.UTC),
        retain_until=until,
    )


def _use_candidates(monkeypatch: pytest.MonkeyPatch, source: str, candidates: str) -> None:
    if source == "user":
        config_settings.save_config({**config_settings.load_config(), "execute_models": candidates})
    else:
        monkeypatch.setattr(config_resolution, "_allocated_stage_candidates", lambda *_args: candidates)
        real = config_resolution._decided_payments
        monkeypatch.setattr(
            config_resolution, "_decided_payments", lambda engine: ("subscription",) if engine == "agy" else real(engine)
        )


def _exhaust(agy: _Agy, how: str, candidate: tuple[str, str, str] = _GEMINI) -> None:
    resets_at = time.time() + 5 * 86400
    agy.exhaust_subscription()
    if how == "observation":
        _observe_gemini_exhausted(resets_at)
    elif how == "record":
        _record_exhausted(candidate, resets_at)


def _register_key() -> None:
    config_settings.save_config({**config_settings.load_config(), "gemini_credits_api_key": _KEY})


class _StartedBackend(FakeBackend):
    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        session = await super().start(*args, **kwargs)
        session.observe_model_output()
        return session


@contextlib.asynccontextmanager
async def _manager() -> AsyncGenerator[server_manager.AgentsServerManager]:
    async with server_manager.AgentsServerManager() as manager:
        for engine in ("claude", "codex"):
            _install_backend(manager, engine, _StartedBackend(manager.sessions, engine, "reply_started"))
        yield manager


def _reject_credits() -> None:
    usage_materials.synchronize(usage_control.local_store())
    usage_materials.observe_gemini_rejection(_KEY)
    assert not usage_materials.credits_available(_KEY)


async def _finished(manager: server_manager.AgentsServerManager, response: manager_types.Started):
    session = manager.sessions[response["session_id"]]
    while not session.terminal:
        await asyncio.sleep(0.01)
    return session


_SOURCES = pytest.mark.parametrize("source", ["user", "decision"])
_EXHAUSTIONS = pytest.mark.parametrize("how", ["observation", "record", "notice"])


@_SOURCES
@_EXHAUSTIONS
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_exhausted_gemini_candidate_starts_with_credits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: str, how: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, source, "agy:gemini-4-neon/medium")
    _exhaust(agy, how)
    async with _manager() as manager:
        response = await manager.start("execute", "作業", str(tmp_path))
        assert (response["engine"], response["model"]) == _GEMINI[:2]
        session = await _finished(manager, response)
    assert session.status == "completed", session.error
    assert session.gemini_connection == "credits"
    launches = agy.launches()
    assert launches[-1]["api"] and launches[-1]["key"] == _KEY
    expected = [False, True] if how == "notice" else [True]
    assert [launch["api"] for launch in launches] == expected, "枯渇が分かっていればサブスクリプションで起動し直さない"


@_EXHAUSTIONS
@pytest.mark.parametrize("credits", ["unregistered", "rejected"])
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_without_usable_credits_exhausted_candidate_is_still_excluded(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, how: str, credits: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    if credits == "rejected":
        _register_key()
        _reject_credits()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium")
    _exhaust(agy, how)
    async with _manager() as manager:
        if how != "observation":
            response = await manager.start("execute", "作業", str(tmp_path))
            session = await _finished(manager, response)
            assert session.status == "failed" and session.gemini_connection is None
            reason = manager._unavailable_reason(session)
            assert reason is not None and candidate_exclusions.quota_exclusion("agy", reason)
        else:
            with pytest.raises((session_errors.CandidatesQuotaExhausted, session_errors.ActionableRuntimeError)):
                await manager.start("execute", "作業", str(tmp_path))
    assert not any(launch["api"] for launch in agy.launches())


@_EXHAUSTIONS
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_subscription_only_never_moves_to_credits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium")
    _exhaust(agy, how)
    for name, value in connection_limit.subscription_only("agy", {}).items():
        monkeypatch.setenv(name, value)
    async with _manager() as manager:
        if how == "observation":
            with pytest.raises((session_errors.CandidatesQuotaExhausted, session_errors.ActionableRuntimeError)):
                await manager.start("execute", "作業", str(tmp_path))
        else:
            session = await _finished(manager, await manager.start("execute", "作業", str(tmp_path)))
            assert session.status == "failed" and session.gemini_connection is None
    assert not any(launch["api"] for launch in agy.launches())


@pytest.mark.usefixtures("agents_server_isolation")
def test_rejection_is_released_after_six_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    config_settings.save_config({"gemini_credits_api_key": _KEY})
    now = time.time()
    _reject_credits()
    assert config_resolution.agy_payments(_GEMINI[1]) == ("subscription",)
    monkeypatch.setattr(time, "time", lambda: now + 6 * 3600 - 60)
    assert config_resolution.agy_payments(_GEMINI[1]) == ("subscription",)
    monkeypatch.setattr(time, "time", lambda: now + 6 * 3600 + 60)
    assert config_resolution.agy_payments(_GEMINI[1]) == ("subscription", "credits")


@pytest.mark.parametrize("how", ["observation", "notice"])
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_gemini_candidate_after_exhausted_non_gemini_starts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:claude-sonnet-5-5/medium,agy:gemini-4-neon/medium")
    _exhaust(agy, how)
    async with _manager() as manager:
        response = await manager.start("execute", "作業", str(tmp_path))
        assert (response["engine"], response["model"]) == _GEMINI[:2]
        session = await _finished(manager, response)
    assert (response["model"], session.gemini_connection, session.status) == (_GEMINI[1], "credits", "completed")
    assert tuple(response["excluded_candidates"][0][key] for key in ("engine", "model", "effort")) == _CLAUDE
    assert not any(launch["api"] for launch in agy.launches()[:-1]), "Gemini系以外は特典の経路で起動しない"


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_busy_credit_slot_moves_to_the_next_candidate(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium,claude:opus/medium")
    _exhaust(agy, "observation")
    async with _manager() as manager:
        with gemini.credit_slot():
            response = await manager.start("execute", "作業", str(tmp_path))
    assert response["engine"] == "claude"
    assert agy.launches() == []


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_successor_of_a_limited_session_starts_with_credits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium")
    agy.exhaust_subscription()
    async with _manager() as manager:
        predecessor = await _finished(manager, await manager.start("execute", "作業", str(tmp_path)))
        assert predecessor.status == "failed" and predecessor.gemini_connection is None
        _register_key()
        monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_kwargs: "前任の作業を引き継ぐ")
        response = await manager.start_handoff(predecessor.session_id)
        assert response["engine"] == "agy"
        session = await _finished(manager, response)
    assert (session.gemini_connection, session.status) == ("credits", "completed")


@_SOURCES
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_remaining_subscription_starts_unchanged(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, source, "agy:gemini-4-neon/medium")
    async with _manager() as manager:
        response = await manager.start("execute", "作業", str(tmp_path))
        session = await _finished(manager, response)
    assert (session.gemini_connection, session.status) == (None, "completed")
    (launch,) = agy.launches()
    assert launch == {"api": False, "key": None, "argv": ["acp", "--dangerously-skip-permissions"]}


@pytest.mark.parametrize(
    ("model", "decided", "registered", "expected"),
    [
        ("gemini-4-neon", (), True, ("subscription", "credits")),
        ("gemini-4-neon", ("subscription",), True, ("subscription", "credits")),
        ("gemini-4-neon", ("credits", "subscription"), True, ("credits", "subscription")),
        ("gemini-4-neon", ("credits",), True, ("credits", "subscription")),
        ("gemini-4-neon", ("payg",), True, ("payg", "subscription", "credits")),
        ("gemini-4-neon", (), False, ("subscription",)),
        ("gemini-4-neon", ("credits", "subscription"), False, ("subscription", "credits")),
        ("claude-sonnet-5-5", ("subscription",), True, ("subscription",)),
        (None, (), True, ("subscription",)),
    ],
)
@pytest.mark.usefixtures("agents_server_isolation")
def test_agy_payment_order(
    monkeypatch: pytest.MonkeyPatch, model: str | None, decided: tuple[str, ...], registered: bool, expected: tuple[str, ...]
) -> None:
    if registered:
        config_settings.save_config({"gemini_credits_api_key": _KEY})
    monkeypatch.setattr(config_resolution, "_decided_payments", lambda _engine: decided)
    assert config_resolution.agy_payments(model) == expected
    assert config_resolution.agy_payment(model) == expected[0]


@pytest.mark.parametrize("subscription", ["remaining", "exhausted"])
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_depleted_credits_restart_with_the_same_candidate_on_subscription(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, subscription: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium,claude:opus/medium")
    monkeypatch.setattr(
        config_resolution, "_decided_payments", lambda engine: ("credits", "subscription") if engine == "agy" else ()
    )
    usage_materials.synchronize(usage_control.local_store())
    agy.deplete_credits()
    if subscription == "exhausted":
        _exhaust(agy, "observation")
    async with _manager() as manager:
        response = await manager.start("execute", "作業", str(tmp_path))
        if subscription == "exhausted":
            assert response["engine"] == "claude"
        else:
            assert (response["engine"], response["model"]) == _GEMINI[:2]
            session = await _finished(manager, response)
            assert (session.gemini_connection, session.status) == (None, "completed"), session.error
            following = await _finished(manager, await manager.start("execute", "続きの作業", str(tmp_path)))
            assert (following.gemini_connection, following.status) == (None, "completed"), following.error
    assert not usage_materials.credits_available(_KEY)
    snapshot = usage_materials.synchronize(usage_control.local_store())
    row = next(row for row in snapshot.permissions if row.account.account.product == "agy")
    assert "credits" not in row.connection_refs
    assert any(row.engine == "agy" and any(window.rejected for window in row.windows or ()) for row in snapshot.observations), (
        "402の拒否が観測として残る"
    )
    expected = [True] if subscription == "exhausted" else [True, False, False]
    assert [launch["api"] for launch in agy.launches()] == expected


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_depleted_credits_after_the_start_response_continue_on_subscription(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium")
    monkeypatch.setattr(
        config_resolution, "_decided_payments", lambda engine: ("credits", "subscription") if engine == "agy" else ()
    )
    monkeypatch.setattr(state, "AGY_START_AVAILABILITY_TIMEOUT", 0.01)
    usage_materials.synchronize(usage_control.local_store())
    agy.deplete_credits()
    async with _manager() as manager:
        with agy.held_reply():
            response = await manager.start("execute", "作業", str(tmp_path))
            assert response["status"] == "running"
        predecessor = await _finished(manager, response)
        assert predecessor.status == "failed" and "402" in str(predecessor.error)
        monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_kwargs: "前任の作業を引き継ぐ")
        successor = await manager.start_handoff(predecessor.session_id)
        assert (successor["engine"], successor["model"]) == _GEMINI[:2]
        session = await _finished(manager, successor)
    assert (session.gemini_connection, session.status) == (None, "completed"), session.error
    assert [launch["api"] for launch in agy.launches()] == [True, False]
