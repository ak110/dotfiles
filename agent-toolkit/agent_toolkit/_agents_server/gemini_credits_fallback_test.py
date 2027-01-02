from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import os
import pathlib
import re
import stat
import sys
import time
from collections.abc import AsyncGenerator, Generator
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    antigravity,
    backends,
    configured_model,
    gemini,
    launch_admission,
    manager_types,
    session_errors,
    session_handoff,
    state,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import (
    candidate_exclusions,
    config_resolution,
    config_settings,
    config_stage_models,
    usage_control,
    usage_materials,
)
from agent_toolkit._common import (
    antigravity_cli,
    connection_limit,
    model_catalog,
    payg_budget,
    payg_spending,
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

if sys.argv[1:] == ["models"]:
    # 実機の`agy models`は、`GEMINI_API_KEY`があってもサブスクリプションの一覧を返す（agy 1.6.5）。
    print("Fetching available models...")
    print("gemini-4-neon-medium\\tGemini Neon (Medium)")
    print("gemini-helium-medium\\tGemini Helium (Medium)")
    sys.exit()
if sys.argv[1:] not in (["acp"], ["acp", "--dangerously-skip-permissions"]):
    print("Usage: agy acp [flags]")
    sys.exit(1)
api = False
api_models = ["gemini-4-neon", "gemini-4-argon"]
identifier = "conv-" + str(os.getpid())
methods = [{{"id": "oauth-personal"}}, {{"id": "gemini-api-key"}}]
capabilities = {{"loadSession": True}}
initialized = {{"protocolVersion": 1, "authMethods": methods, "agentCapabilities": capabilities}}
replies = {{"initialize": initialized, "session/load": {{}}, "session/new": {{"sessionId": identifier}}}}
replies["session/new"]["models"] = {{"availableModels": [{{"modelId": name + "-medium"}} for name in api_models]}}
for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "authenticate":
        api = request["params"] == {{"methodId": "gemini-api-key"}}
    if request["method"] == "session/set_config_option" and api and request["params"]["configId"] == "model":
        if request["params"]["value"] not in api_models:
            error = {{"code": -32602, "message": "Unknown model ID: " + request["params"]["value"]}}
            print(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "error": error}}), flush=True)
            continue
    if request["method"] in ("session/new", "session/load"):
        with open({ledger!r}, "a", encoding="utf-8") as ledger:
            record = {{"api": api, "key": os.environ.get("GEMINI_API_KEY"), "argv": sys.argv[1:]}}
            if "sessionId" in request["params"]:
                record["loaded"] = identifier = request["params"]["sessionId"]
            ledger.write(json.dumps(record) + "\\n")
    if request["method"] == "session/load" and not api and os.path.isfile({ledger!r} + ".silent"):
        continue
    if request["method"] == "session/new" and not api and os.path.isfile({ledger!r} + ".unknown"):
        sys.exit("unknown model")
    if request["method"] == "session/prompt":
        exhausted = os.path.isfile({ledger!r} + ".exhausted")
        depleted = os.path.isfile({ledger!r} + ".depleted")
        text = "\\n⚠ Weekly quota reached. Resets in 120h0m0s.\\n" if exhausted and not api else "状態: completed"
        while os.path.isfile({ledger!r} + ".held"):
            time.sleep(0.01)
        if depleted and api:
            with open({ledger!r} + ".depleted", encoding="utf-8") as marker:
                text = (marker.read() + "\\n\\n").lstrip() + {depleted_notice!r}
        head, separator, tail = text.partition("\\n\\n⚠")
        for part in (head, separator + tail) if separator else (text,):
            chunk = {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": part}}}}
            notice = {{"method": "session/update", "params": {{"sessionId": identifier, "update": chunk}}}}
            print(json.dumps({{"jsonrpc": "2.0", **notice}}), flush=True)
        while api and depleted and os.path.isfile({ledger!r} + ".hold"):
            time.sleep(0.01)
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

    def deplete_credits(self, *, after_work: bool = False) -> None:
        pathlib.Path(str(self.ledger) + ".depleted").write_text("作業中" if after_work else "", encoding="utf-8")

    def mark(self, name: str) -> pathlib.Path:
        marker = pathlib.Path(f"{self.ledger}.{name}")
        marker.touch()
        return marker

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
    assert [launch["api"] for launch in launches] == [True]


@pytest.mark.parametrize("payg", [False, True])
@pytest.mark.parametrize("subscription", ["usable", "rejected", "not-listed", "exhausted"])
@pytest.mark.parametrize("credits", ["usable", "rejected", "not-listed", "unregistered"])
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_configured_gemini_starts_on_the_first_connection_that_can_use_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, credits: str, subscription: str, payg: bool
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    opened = gemini._open

    def open_connection(resources: contextlib.AsyncExitStack, kind: str, *args: Any) -> gemini.Connection:
        return gemini.Connection("payg", "dummy-payg") if kind == "payg" else opened(resources, kind, *args)

    monkeypatch.setattr(gemini, "_open", open_connection)
    monkeypatch.setattr(config_resolution, "agy_payg_ready", lambda _model: payg)
    monkeypatch.setattr(payg_budget, "gemini_models", lambda: ({_GEMINI[1]: None}, None))
    monkeypatch.setattr(config_resolution, "_allocated_stage_candidates", lambda *_args: "claude:opus/medium")
    config_settings.save_config(
        {
            **config_settings.load_config(),
            "execute_models": "agy:gemini-4-neon/medium",
            "gemini_payg_api_key": "dummy-payg" if payg else "",
        }
    )
    if credits != "unregistered":
        _register_key()
    unlisted = set()
    for kind, trouble in (("credits", credits), ("subscription", subscription)):
        scope = config_stage_models.connection_scope("agy", kind)
        if trouble == "not-listed":
            unlisted.update({scope, "agy"} if kind == "subscription" else {scope})
        elif trouble == "rejected":
            now = datetime.datetime.now(datetime.UTC)
            stop_reasons.record("execute", "delegate", _GEMINI, "modelRejected", now=now, scope=scope)
    monkeypatch.setattr(
        model_catalog, "cached", lambda scope: {"other": None} if scope in unlisted else {_GEMINI[1]: ["medium"]}
    )
    if subscription == "exhausted":
        _exhaust(agy, "record")
    states = {"credits": credits, "subscription": subscription, "payg": "usable" if payg else "off"}
    expected = next((kind for kind, trouble in states.items() if trouble == "usable"), None)
    async with _manager() as manager:
        response = await manager.start("execute", "作業", str(tmp_path))
        if expected is None:
            assert response["engine"] == "claude"
            return
        assert response["engine"] == "agy"
        session = await _finished(manager, response)
    assert (session.gemini_connection or "subscription", session.status) == (expected, "completed"), session.error


@pytest.mark.parametrize("stage", ["execute", "agy:gemini-helium/medium"])
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_model_the_api_key_cannot_use_starts_on_the_subscription_even_after_the_list_is_refetched(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    cached = model_catalog.cached
    agy = _Agy(tmp_path, monkeypatch)
    monkeypatch.setattr(model_catalog, "cached", cached)
    monkeypatch.setattr(config_resolution, "agy_payg_ready", lambda _model: False)
    _register_key()
    _use_candidates(monkeypatch, "user", "agy:gemini-helium/medium")
    now = time.time()
    async with _manager() as manager:
        for elapsed in (0, 3601):
            monkeypatch.setattr(time, "time", lambda elapsed=elapsed: now + elapsed)
            session = await _finished(manager, await manager.start(stage, "作業", str(tmp_path)))
            assert (session.model, session.gemini_connection, session.status) == ("gemini-helium", None, "completed")
        _use_candidates(monkeypatch, "user", "agy:gemini-4-neon/medium")
        session = await _finished(manager, await manager.start("execute", "作業", str(tmp_path)))
        assert (session.model, session.gemini_connection, session.status) == ("gemini-4-neon", "credits", "completed")
    assert [launch["api"] for launch in agy.launches() if len(launch["argv"]) > 1] == [False, False, True]
    assert config_stage_models.connection_catalog("agy", "credits", fetch=False) == {
        "gemini-4-neon": ["medium"],
        "gemini-4-argon": ["medium"],
    }


@pytest.mark.usefixtures("agents_server_isolation")
def test_configured_third_party_model_on_agy_does_not_borrow_gemini_credits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Agy(tmp_path, monkeypatch)
    _register_key()
    candidate = "agy:claude-sonnet-5-5/medium"
    assert config_resolution.usable_user_candidates("execute", candidate, None) == candidate
    _record_exhausted(_CLAUDE, time.time() + 86400)
    assert not config_resolution.usable_user_candidates("execute", candidate, None)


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
async def test_subscription_only_uses_credits_and_never_moves_to_payg(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    config_settings.save_config(
        {**config_settings.load_config(), "gemini_payg_api_key": "payg-key", "gemini_payg_weekly_budget_usd": "unlimited"}
    )
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium")
    _exhaust(agy, how)
    for name, value in connection_limit.subscription_only("agy", {}).items():
        monkeypatch.setenv(name, value)
    async with _manager() as manager:
        session = await _finished(manager, await manager.start("execute", "作業", str(tmp_path)))
        assert session.status == "completed" and session.gemini_connection == "credits"
    assert [launch["api"] for launch in agy.launches()] == [True]

    _reject_credits()
    async with _manager() as manager:
        if how == "observation":
            with pytest.raises((session_errors.CandidatesQuotaExhausted, session_errors.ActionableRuntimeError)):
                await manager.start("execute", "作業", str(tmp_path))
        else:
            session = await _finished(manager, await manager.start("execute", "作業", str(tmp_path)))
            assert session.status == "failed" and session.gemini_connection is None
    assert [launch["api"] for launch in agy.launches()] == [True] or all(not launch["api"] for launch in agy.launches()[1:])


@pytest.mark.usefixtures("agents_server_isolation")
def test_rejection_is_released_after_the_shared_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    config_settings.save_config({"gemini_credits_api_key": _KEY})
    now = time.time()
    _reject_credits()
    assert config_resolution.agy_payments(_GEMINI[1]) == ("subscription",)
    monkeypatch.setattr(time, "time", lambda: now + usage_observation.CREDIT_SHORTAGE_TTL_SECONDS - 60)
    assert config_resolution.agy_payments(_GEMINI[1]) == ("subscription",)
    monkeypatch.setattr(time, "time", lambda: now + usage_observation.CREDIT_SHORTAGE_TTL_SECONDS + 60)
    assert config_resolution.agy_payments(_GEMINI[1]) == ("credits", "subscription")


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


@pytest.mark.parametrize(("kind", "fallback"), [("payg", _CLAUDE[1]), ("credits", "gemini-4-hydrogen")])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_gemini_api_refusal_only_skips_that_candidate_for_this_launch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str, fallback: str
) -> None:
    _Agy(tmp_path, monkeypatch)
    _use_candidates(monkeypatch, "decision", f"agy:gemini-4-neon/medium,agy:{fallback}/medium")
    monkeypatch.setattr(model_catalog, "cached", lambda _scope: {_GEMINI[1]: ["medium"], fallback: ["medium"]})
    config_settings.save_config({f"gemini_{kind}_api_key": _KEY})

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise payg_spending.Refused("Gemini PAYG budget reached")

    async with _manager() as manager:
        with monkeypatch.context() as refusal:
            refusal.setattr(gemini, "start_order", lambda model, _effort: (kind,) if model == _GEMINI[1] else ("subscription",))
            refusal.setattr(usage_materials, "credits_available", lambda _key: False)
            refusal.setattr(payg_budget, "gemini_models", lambda: ({_GEMINI[1]: None}, None))
            refusal.setattr(config_resolution, "open_payg_turn", refuse)
            response = await manager.start("execute", "作業", str(tmp_path))
            session = await _finished(manager, response)
            assert (session.engine, session.model, session.gemini_connection, session.status) == (
                "agy",
                fallback,
                None,
                "completed",
            )
            (excluded,) = response["excluded_candidates"]
            assert excluded["model"] == _GEMINI[1]
            assert _GEMINI not in stop_reasons.load_stops("execute", "delegate", now=datetime.datetime.now(datetime.UTC))
        recovered = await _finished(manager, await manager.start("execute", "次の作業", str(tmp_path)))
        assert (recovered.model, recovered.status) == (_GEMINI[1], "completed")


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", ["rejected", "depleted", "mid-turn"])
async def test_a_conversation_started_with_credits_continues_on_the_subscription(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium")
    usage_materials.synchronize(usage_control.local_store())
    async with _manager() as manager:
        session = await _finished(manager, await manager.start("execute", "作業", str(tmp_path)))
        assert (session.gemini_connection, session.status) == ("credits", "completed"), session.error
        if trouble == "rejected":
            _reject_credits()
        else:
            agy.deplete_credits(after_work=trouble == "mid-turn")
        await manager.send_message(session.session_id, "続きの作業")
        while not session.terminal:
            await asyncio.sleep(0.01)
    assert (session.gemini_connection, session.status) == (None, "completed"), session.error
    retried = trouble in {"depleted", "mid-turn"}
    turns = [(launch["api"], launch.get("loaded")) for launch in agy.launches()]
    assert turns == [(True, None), *([(True, session.session_id)] if retried else []), (False, session.session_id)]


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("payg", [False, True])
async def test_a_continued_conversation_skips_a_connection_without_its_model(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, payg: bool
) -> None:
    _Agy(tmp_path, monkeypatch)
    _register_key()
    _reject_credits()
    monkeypatch.setattr(config_resolution, "agy_payg_ready", lambda _model: payg)
    opened = gemini._open

    def open_connection(resources: contextlib.AsyncExitStack, kind: str, *args: Any) -> gemini.Connection:
        return gemini.Connection("payg", "dummy-payg") if kind == "payg" else opened(resources, kind, *args)

    monkeypatch.setattr(gemini, "_open", open_connection)
    monkeypatch.setattr(model_catalog, "cached", lambda scope: {"other": None} if scope == "agy" else {_GEMINI[1]: ["medium"]})
    async with contextlib.AsyncExitStack() as resources:
        connection = gemini.acquire(resources, *_GEMINI[1:], "conversation", "credits", 2)
    assert (connection and connection.kind) == ("payg" if payg else None)


@pytest.mark.parametrize("credits", ["usable", "not-listed", "other-effort"])
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_exhausted_gemini_counts_as_another_candidate_only_when_credits_offer_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, credits: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium")
    _exhaust(agy, "observation")
    _exhaust(agy, "record")
    offered = {"usable": {_GEMINI[1]: ["medium"]}, "not-listed": {"other": None}, "other-effort": {_GEMINI[1]: ["high"]}}
    scope = config_stage_models.connection_scope("agy", "credits")
    monkeypatch.setattr(model_catalog, "cached", lambda asked: offered[credits] if asked == scope else {_GEMINI[1]: ["medium"]})
    usable = credits == "usable"
    session = state.SessionState("limited", str(tmp_path), engine="claude", model="opus", model_type="execute")
    assert configured_model.has_other_pass1_candidate(session) is usable
    assert (await configured_model.changed_model_error(session) is not None) is usable
    with contextlib.nullcontext() if usable else pytest.raises(backends.StartCandidateUnavailable):
        launch_admission.check_antigravity_quota(*_GEMINI[1:])


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["interrupted", "switching", "silent", "child-finished"])
async def test_a_rejection_in_the_middle_of_work_respects_what_happened_before_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium")
    usage_materials.synchronize(usage_control.local_store())
    agy.deplete_credits(after_work=True)
    hold = agy.mark("hold")
    wait_for = asyncio.wait_for

    async def expire_after_the_request(fut: Any, timeout: float | None) -> Any:
        if timeout == state.SESSION_INITIALIZATION_TIMEOUT:
            while len(agy.launches()) < 2 and not fut.done():
                await asyncio.sleep(0.01)
            timeout = 0.2
        return await wait_for(fut, timeout)

    async with _manager() as manager:
        response = await manager.start("execute", "作業", str(tmp_path))
        session = manager.sessions[response["session_id"]]
        while "Error 402" not in session.agent_message:
            await asyncio.sleep(0.01)
        if event == "interrupted":
            await manager._backend("agy").interrupt(session)
        elif event == "switching":
            agy.mark("silent")
            launch = asyncio.create_subprocess_exec
            processes: list[asyncio.subprocess.Process] = []

            async def observe(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
                process = await launch(*args, **kwargs)
                processes.append(process)
                return process

            monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
            hold.unlink()
            while len(agy.launches()) < 2:
                await asyncio.sleep(0.01)
            backend = manager._backend("agy")
            assert isinstance(backend, antigravity.AntigravityManager)
            tasks = tuple(backend._tasks)
            assert len(tasks) == 2 and set(backend._task_sessions) == set(tasks)
            await backend.interrupt(session)
            assert all(task.done() for task in tasks) and not backend._processes
            assert len(processes) == 1 and processes[0].returncode is not None
            assert session.status == "interrupted" and session.result_available
            return
        elif event == "silent":
            agy.mark("silent")
            monkeypatch.setattr(asyncio, "wait_for", expire_after_the_request)
        else:
            session.terminal_child_session_ids.add("child")
        hold.unlink()
        async with asyncio.timeout(20):
            while not (session.terminal or session.agent_message == "状態: completed"):
                await asyncio.sleep(0.01)
        if event == "child-finished":
            assert "child" in session.terminal_child_session_ids
        elif event == "interrupted":
            assert session.status == "interrupted" and not session.interrupt_requested
        else:
            assert session.status == "failed", session.agent_message
    assert [launch["api"] for launch in agy.launches()] == ([True] if event == "interrupted" else [True, False])


@pytest.mark.usefixtures("agents_server_isolation")
def test_credits_rejected_between_the_check_and_the_launch_leave_the_subscription_notice(monkeypatch) -> None:
    config_settings.save_config({"gemini_credits_api_key": _KEY})
    _reject_credits()
    monkeypatch.setattr(config_resolution, "agy_payg_ready", lambda _model: False)
    monkeypatch.setattr(gemini.antigravity_usage, "antigravity_exhausted_until", lambda *_args, **_kwargs: time.time() + 99)
    assert gemini.acquire(contextlib.AsyncExitStack(), _GEMINI[1], None, None, None, 1) is None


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
async def test_credits_are_used_while_the_subscription_remains(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, source, "agy:gemini-4-neon/medium")
    async with _manager() as manager:
        response = await manager.start("execute", "作業", str(tmp_path))
        session = await _finished(manager, response)
    assert (session.gemini_connection, session.status) == ("credits", "completed")
    (launch,) = agy.launches()
    assert launch == {"api": True, "key": _KEY, "argv": ["acp", "--dangerously-skip-permissions"]}


@pytest.mark.parametrize(
    ("model", "mode", "registered", "payg", "expected"),
    [
        ("gemini-4-neon", "all", True, True, ("credits", "subscription", "payg")),
        ("gemini-4-neon", "exclude", True, True, ("credits", "subscription")),
        ("gemini-4-neon", "only", True, True, ("payg",)),
        ("gemini-4-neon", "only", True, False, ()),
        ("gemini-4-neon", "all", False, False, ("subscription",)),
        ("claude-sonnet-5-5", "all", True, False, ("subscription",)),
        (None, "all", True, False, ("subscription",)),
    ],
)
@pytest.mark.usefixtures("agents_server_isolation")
def test_agy_payment_order(
    monkeypatch: pytest.MonkeyPatch,
    model: str | None,
    mode: config_resolution.PaygMode,
    registered: bool,
    payg: bool,
    expected: tuple[str, ...],
) -> None:
    if registered:
        config_settings.save_config({"gemini_credits_api_key": _KEY})
    monkeypatch.setattr(config_resolution, "agy_payg_ready", lambda _model: payg)
    with config_resolution.payg_mode_scope(mode):
        assert config_resolution.agy_payments(model) == expected


@pytest.mark.parametrize("subscription", ["remaining", "exhausted"])
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_depleted_credits_restart_with_the_same_candidate_on_subscription(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, subscription: str
) -> None:
    caplog.set_level("INFO")
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium,claude:opus/medium")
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
    failed = re.findall(r"cli_session_failure session_id=(\S+) .*message=Gemini API: HTTP 402 ", caplog.text)
    assert len(failed) == 1 and re.findall(r"agy_credits_recovered session_id=(\S+)", caplog.text) == failed
    expected = [True] if subscription == "exhausted" else [True, False, False]
    assert [launch["api"] for launch in agy.launches()] == expected


@pytest.mark.parametrize("default", ["claude:opus/medium", "agy:gemini-4-neon/medium"])
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_depleted_credits_are_recorded_as_recovered_only_when_the_default_candidates_start(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, default: str
) -> None:
    caplog.set_level("INFO")
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "user", "agy:gemini-4-neon/medium")
    _use_candidates(monkeypatch, "decision", default)
    usage_materials.synchronize(usage_control.local_store())
    agy.deplete_credits()
    agy.mark("unknown")
    async with _manager() as manager:
        if default.startswith("claude"):
            assert (await manager.start("execute", "作業", str(tmp_path)))["engine"] == "claude"
        else:
            with pytest.raises(RuntimeError, match="no available model candidates"):
                await manager.start("execute", "作業", str(tmp_path))
    failed = re.findall(r"cli_session_failure session_id=(\S+) .*message=Gemini API: HTTP 402 ", caplog.text)
    recovered = re.findall(r"agy_credits_recovered session_id=(\S+)", caplog.text)
    assert len(failed) == 1 and recovered == (failed if default.startswith("claude") else [])


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_model_rejected_after_the_switch_to_subscription_is_recorded_on_subscription(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium,claude:opus/medium")
    usage_materials.synchronize(usage_control.local_store())
    agy.deplete_credits()
    agy.mark("unknown")
    async with _manager() as manager:
        assert (await manager.start("execute", "作業", str(tmp_path)))["engine"] == "claude"
    assert [launch["api"] for launch in agy.launches()][:2] == [True, False]
    rejected = {
        kind: stop_reasons.rejected_models(config_stage_models.connection_scope("agy", kind))
        for kind in ("credits", "subscription")
    }
    assert not rejected["credits"] and _GEMINI[1] in rejected["subscription"]


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_depleted_credits_after_the_start_response_continue_on_subscription(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agy = _Agy(tmp_path, monkeypatch)
    _register_key()
    _use_candidates(monkeypatch, "decision", "agy:gemini-4-neon/medium")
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
