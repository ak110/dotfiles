from __future__ import annotations

import asyncio
import contextlib
import datetime
import itertools
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest
import quart

from agent_toolkit._agents_server import antigravity, gemini, launch_admission
from agent_toolkit._atk import config_resolution, config_settings, usage_control, usage_materials
from agent_toolkit._atk.serve import settings_routes, shell_routes
from agent_toolkit._atk.serve.config import ServeConfig
from agent_toolkit._common import env_values, model_catalog, model_pricing, payg_budget, session_registry, storage_locations
from agent_toolkit._testing.config_support import _isolate_platformdirs, _isolate_serve_environment_fixture, _main

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]

_KEY = "gemini_credits_api_key"
_MODEL = "gemini-4-neon"


@pytest.mark.asyncio
async def test_key_changes_are_local_and_never_shown(tmp_path: Path, capsys, monkeypatch):
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: ())
    first, second = "dummy-for-cli", "dummy-for-settings"
    assert _KEY not in config_settings.SHARED_SETTING_KEYS
    assert "google_benefit" not in usage_control.projection()
    await app.startup()
    try:
        client = app.test_client()
        assert _main(tmp_path, "config", "set", _KEY, first) == 0
        assert first not in config_settings.config_file_path().read_text()
        response = await client.get("/api/settings")
        data = await response.get_json()
        assert first not in json.dumps(data)
        assert data["settings"][_KEY]["secret"] and data["settings"][_KEY]["saved"] == env_values.MASK

        async def save(value, status):
            response = await client.post("/api/settings", json={"action": "set", "key": _KEY, "value": value})
            assert response.status_code == status
            assert second not in await response.get_data(as_text=True)

        await save(second, 200)
        assert config_settings.load_config()[_KEY] == second
        await save(env_values.MASK, 400)
        assert config_settings.load_config()[_KEY] == second
        assert _main(tmp_path, "config", "get", _KEY) == 0
        assert _main(tmp_path, "config", "show") == 0
        assert _main(tmp_path, "config", "snapshot", "--read-only") == 0
        out, err = capsys.readouterr()
        assert env_values.MASK in out
        assert not any(secret in out + err for secret in (first, second))
        assert env_values.GEMINI_NOTICE in err
        await save("", 200)
        assert not config_settings.load_config().get(_KEY)
        assert _main(tmp_path, "config", "get", _KEY) == 0
        assert not capsys.readouterr().out.strip()
        await save(first, 200)
        assert _main(tmp_path, "config", "set", _KEY, "--clear") == 0
        assert "google_benefit" not in usage_control.projection()
    finally:
        await app.shutdown()


# agy 1.5.31のACPは、認証要求の無い接続のsession/newを拒否した（2026-12-16、euryale）。 pyfltr: allow-comment
_FAKE_AGY = """#!{python}
import json
import os
import sys

import time
identifier = "conv-google-" + str(os.getpid())
billing = json.loads({billing!r})
keys = sorted(name for name in os.environ if name.upper() in {{"GEMINI_API_KEY", "GOOGLE_API_KEY"}})
if sys.argv[1:] != ["acp", "--dangerously-skip-permissions"]:
    print("Usage: agy acp [flags]")
    sys.exit(1)
api = False
login = False

def emit(**fields):
    print(json.dumps({{"jsonrpc": "2.0", **fields}}), flush=True)

for line in sys.stdin:
    message = json.loads(line)
    match message["method"]:
        case "initialize":
            methods = [{{"id": "oauth-personal"}}, {{"id": "gemini-api-key"}}]
            emit(id=message["id"], result={{"protocolVersion": 1, "authMethods": methods}})
        case "authenticate" if message["params"] == {{"methodId": "oauth-personal"}}:
            login = True
            emit(id=message["id"], result={{}})
        case "authenticate":
            assert message["params"] == {{"methodId": "gemini-api-key"}}
            assert os.environ["GEMINI_API_KEY"] == billing["expected"]
            api = True
            emit(id=message["id"], result={{}})
        case "session/new" if not (api or login):
            emit(id=message["id"], error={{"code": -32000, "message": "Authentication required"}})
        case "session/new":
            charge = {{"api": api, "keys": keys}}
            if api:
                mode = billing["mode"]
                if mode is None or billing["account"] != billing["benefit_account"]:
                    charge["purchased"] = 0.0 if mode is None else 1.0
                elif mode == "postpay":
                    charge["benefit" if billing["benefit"] > 0 else "postpay"] = 1.0
                elif billing["purchased"] > 0:
                    charge["benefit" if billing["benefit"] > 0 else "purchased"] = 1.0
            with open({ledger!r}, "a", encoding="utf-8") as ledger:
                ledger.write(json.dumps(charge) + "\\n")
            emit(id=message["id"], result={{"sessionId": identifier}})
        case "session/set_config_option":
            emit(id=message["id"], result={{}})
        case "session/prompt":
            while os.path.isfile({ledger!r}+".hold"):
                time.sleep(0.01)
            text = "状態: completed"
            if api and billing["mode"]=="prepay" and billing["purchased"]==0:
                if billing.get("rejection") == "jsonrpc":
                    emit(id=message["id"],error={{"code":402,"message":"Payment Required"}})
                    continue
                # 実機のagy acpは402をJSON-RPCのerrorでなく、警告文とend_turnで返す（2026-12-16のACPイベントログ）。
                text = (
                    "⚠ agent executor error: generating and executing: Error 402, "
                    "Message: Your prepayment credits are depleted. Status: RESOURCE_EXHAUSTED"
                )
            elif billing.get("mention"):
                text = "状態: completed\\n前回の失敗はError 402（前払い残高の不足）だった。"
            update = {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": text}}}}
            emit(method="session/update", params={{"sessionId": identifier, "update": update}})
            emit(id=message["id"], result={{"stopReason": "end_turn"}})
"""


def _install(
    tmp_path: Path, monkeypatch, kind: str, *, balance: int = 5, rejection: str = "notice", mention: bool = False
) -> Path:
    ledger = tmp_path / "ledger.jsonl"
    state = {
        "rejection": rejection,
        "mention": mention,
        "account": "one",
        "benefit_account": "one",
        "mode": "prepay",
        "benefit": 10,
        "purchased": balance,
        "expected": "dummy-" + kind,
    }
    fake = tmp_path / "agy"
    fake.write_text(_FAKE_AGY.format(python=sys.executable, billing=json.dumps(state), ledger=str(ledger)), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(storage_locations, "process_home", lambda: tmp_path)
    monkeypatch.setattr(model_catalog, "cached", lambda _: {_MODEL: ["medium"]})
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "Gemini_Api_Key"):
        monkeypatch.setenv(name, "dummy-environment-key")
    return ledger


def _select(tmp_path: Path, kind: str):
    result = usage_control.review("claim", None)
    candidate = {"stage": "execute", "engine": "agy", "model": _MODEL, "account": "local-agy", "payment": kind}
    source = tmp_path / "decision.json"
    decision = {
        "reason": "並列で執筆",
        "concurrency": 2,
        "limits": [{"engine": "codex", "wait": "five-hour"}, {"engine": "claude", "wait": "always"}],
        "next_review_at": time.time() + 1200,
        "candidates": [candidate],
    }
    source.write_text(json.dumps({"claim": result["claim"], "decision": decision}))
    usage_control.review("commit", source)


def _refs():
    snapshot = usage_materials.synchronize(usage_control.local_store())
    return next((row.connection_refs for row in snapshot.permissions if row.account.account.product == "agy"), ())


def _usage(tmp_path: Path, name: str):
    path = tmp_path / ".gemini" / "antigravity-cli" / "brain" / name / ".system_generated" / "logs" / "transcript_full.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                # agyの記録は、候補のモデル名の末尾に推論強度を付ける。 pyfltr: allow-comment
                "model": f"{_MODEL}-medium",
                "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
                "usage": {"input_tokens": 1000000, "output_tokens": 0},
            }
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["subscription", "credits", "payg"])
async def test_allocated_agy(tmp_path: Path, monkeypatch, kind):
    ledger = _install(tmp_path, monkeypatch, kind)
    config_settings.save_config({"gemini_api_key": "dummy-old", "google_credits_permitted": "true"})
    assert "credits" not in _refs()
    assert _main(tmp_path, "config", "set", "gemini_api_key", "dummy-forbidden") == 2
    assert _main(tmp_path, "config", "set", _KEY, "dummy-credits") == 0
    assert "credits" in _refs()
    monkeypatch.setitem(model_pricing.MODEL_PRICES, _MODEL, model_pricing.ModelPrice((1, 1, 1, 1), "test"))
    if kind == "payg":
        assert _main(tmp_path, "config", "set", "gemini_payg_api_key", "dummy-payg") == 0
        assert "payg" not in _refs()
        assert _main(tmp_path, "config", "set", "gemini_payg_weekly_budget_usd", "20") == 0
        assert "payg" not in _refs()
        assert "使用量" in config_resolution.payg_budget_status("gemini").reason
        _usage(tmp_path, "prior")
        assert "payg" in _refs()
    _select(tmp_path, kind)
    with config_resolution.payg_mode_scope("exclude", ("execute", ("agy", _MODEL, "medium"))):
        assert config_resolution.agy_payment() == kind
        if kind != "subscription":
            monkeypatch.setattr(
                launch_admission.antigravity_usage, "antigravity_exhausted_until", lambda *a, **kw: time.time() + 99
            )
            launch_admission.check_antigravity_quota(_MODEL)
        async with antigravity.AntigravityManager(publish_registry=True) as backend:
            session = await backend.start("通常の作業", str(tmp_path), _MODEL, "medium", model_type="execute")
            async with asyncio.timeout(10):
                while not session.terminal:
                    await asyncio.sleep(0.01)
            await session.drain_registration()
    assert session.status == "completed"
    info = session_registry.resolve(session.session_id).resume_info
    assert info and info.gemini_connection == (None if kind == "subscription" else kind)
    _usage(tmp_path, session.session_id)
    assert [payg_budget.weekly_payg_spend_usd(engine) for engine in payg_budget.ENGINES] == [0, 0, float(kind == "payg")]
    charge = json.loads(ledger.read_text())
    if kind == "subscription":
        assert charge == {"api": False, "keys": []}
    else:
        assert charge == {"api": True, "keys": ["GEMINI_API_KEY"], "benefit": 1}
    if kind == "payg":
        assert _main(tmp_path, "config", "set", "gemini_payg_weekly_budget_usd", "1") == 0
        assert "payg" not in _refs()


@pytest.mark.asyncio
@pytest.mark.parametrize("rejection", ["notice", "jsonrpc"])
async def test_rejection_rechecked_and_scoped_to_key(tmp_path: Path, monkeypatch, rejection):
    """402を残高不足として観測し、形式の回復で2ターン目を送らない。

    実機の警告文とJSON-RPCのerrorの両方を受ける。  pyfltr: allow-comment
    """
    ledger = _install(tmp_path, monkeypatch, "credits", balance=0, rejection=rejection)
    assert _main(tmp_path, "config", "set", _KEY, "dummy-credits") == 0
    now = time.time()
    for trial in range(2):
        assert "credits" in _refs()
        _select(tmp_path, "credits")
        with config_resolution.payg_mode_scope("exclude", ("execute", ("agy", _MODEL, "medium"))):
            async with antigravity.AntigravityManager() as backend:
                session = await backend.start("執筆", str(tmp_path), _MODEL)
                async with asyncio.timeout(10):
                    while not session.terminal:
                        await asyncio.sleep(0.01)
        assert session.status == "failed" and "HTTP 402" in str(session.error)
        assert session.turn_seq == 1, "402は形式違反として次のturnで回復しない"
        assert usage_control.review_due()
        assert "credits" not in _refs()
        if trial == 0:
            # 見直しの時刻（1200秒後）を過ぎても外したままにし、6時間後に再び試す。  # pyfltr: allow-comment
            monkeypatch.setattr(time, "time", lambda: now + 6 * 3600 - 60)
            assert "credits" not in _refs()
            monkeypatch.setattr(time, "time", lambda: now + 6 * 3600 + 60)
    assert _main(tmp_path, "config", "set", _KEY, "dummy-other") == 0
    assert "credits" in _refs()
    assert _main(tmp_path, "config", "set", _KEY, "--clear") == 0
    assert "credits" not in _refs()
    assert [json.loads(line) for line in ledger.read_text().splitlines()] == [{"api": True, "keys": ["GEMINI_API_KEY"]}] * 2


def test_two_credit_requests():
    for order in set(itertools.permutations("AAABBB")):
        for failures in (set(), {"A"}, {"B"}, {"A", "B"}):
            active = set()
            held = {}
            steps = {"A": 0, "B": 0}
            with contextlib.ExitStack() as cleanup:
                for request in order:
                    steps[request] += 1
                    if steps[request] == 1:
                        stack = cleanup.enter_context(contextlib.ExitStack())
                        if held:
                            with pytest.raises(gemini.StartCandidateUnavailable):
                                stack.enter_context(gemini.credit_slot())
                        else:
                            stack.enter_context(gemini.credit_slot())
                            held[request] = stack
                    elif steps[request] == 2 and request in held:
                        if request in failures:
                            held.pop(request).close()
                        else:
                            active.add(request)
                    elif request in held:
                        active.remove(request)
                        held.pop(request).close()
                    assert len(active) <= 1
                assert not active and not held


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "count"), [("credits", 1), ("payg", 2)])
async def test_parallel_agy(tmp_path: Path, monkeypatch, kind, count):
    ledger = _install(tmp_path, monkeypatch, kind)
    gate = Path(str(ledger) + ".hold")
    gate.touch()
    assert _main(tmp_path, "config", "set", f"gemini_{kind}_api_key", "dummy-" + kind) == 0
    if kind == "payg":
        assert _main(tmp_path, "config", "set", "gemini_payg_weekly_budget_usd", "unlimited") == 0
        assert "payg" not in _refs()
        assert "単価" in config_resolution.payg_budget_status("gemini").reason
        monkeypatch.setitem(model_pricing.MODEL_PRICES, _MODEL, model_pricing.ModelPrice((1, 1, 1, 1), "test"))
        _usage(tmp_path, "prior")
    _select(tmp_path, kind)
    with config_resolution.payg_mode_scope("exclude", ("execute", ("agy", _MODEL, "medium"))):
        async with antigravity.AntigravityManager() as backend:
            try:
                results = await asyncio.gather(
                    *(backend.start("執筆", str(tmp_path), _MODEL) for _ in range(2)), return_exceptions=True
                )
                assert sum(isinstance(r, gemini.StartCandidateUnavailable) for r in results) == 2 - count, [
                    str(r) for r in results if isinstance(r, BaseException)
                ]
                assert len(ledger.read_text().splitlines()) == count
                active = [r for r in results if not isinstance(r, BaseException)]
                assert len(active) == count and not any(r.terminal for r in active)
            finally:
                gate.unlink()
            async with asyncio.timeout(10):
                while not all(r.terminal for r in active):
                    await asyncio.sleep(0.01)
            assert all(r.status == "completed" for r in active)


@pytest.mark.asyncio
async def test_error_402_in_model_output_is_not_a_rejection(tmp_path: Path, monkeypatch):
    """モデルの通常の出力に`Error 402`が含まれても、残高不足と見なさない。  pyfltr: allow-comment"""
    _install(tmp_path, monkeypatch, "credits", mention=True)
    assert _main(tmp_path, "config", "set", _KEY, "dummy-credits") == 0
    _select(tmp_path, "credits")
    with config_resolution.payg_mode_scope("exclude", ("execute", ("agy", _MODEL, "medium"))):
        async with antigravity.AntigravityManager() as backend:
            session = await backend.start("執筆", str(tmp_path), _MODEL)
            async with asyncio.timeout(10):
                while not session.terminal:
                    await asyncio.sleep(0.01)
    assert session.status == "completed", session.error
    assert "credits" in _refs()


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("⚠ agent executor error: generating and executing: Error 402, Message: credits are depleted.", True),
        ("⚠ HTTP 402 Payment Required", True),
        ("状態: completed\nError 402 の調査結果", False),
        ("⚠ Weekly quota reached. Resets in 120h0m0s.", False),
    ],
)
def test_payment_required_notice(message: str, expected: bool) -> None:
    assert gemini.payment_required_notice(message) is expected
