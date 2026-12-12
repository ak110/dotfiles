from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest
import quart

from agent_toolkit._agents_server import antigravity
from agent_toolkit._atk import config_settings, usage_control
from agent_toolkit._atk.serve import settings_routes, shell_routes
from agent_toolkit._atk.serve.config import ServeConfig
from agent_toolkit._common import antigravity_cli, env_values, usage_allocation, usage_permissions
from agent_toolkit._testing.config_support import _isolate_platformdirs, _isolate_serve_environment_fixture, _main

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]

_KEY = "gemini_api_key"


@pytest.mark.asyncio
async def test_key_changes_are_local_and_never_shown(tmp_path: Path, capsys, monkeypatch):
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: ())
    first, second = "dummy-for-cli", "dummy-for-settings"
    assert _KEY not in config_settings.SHARED_SETTING_KEYS
    assert not usage_control.projection()["google_benefit"]["key_registered"]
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
        assert usage_control.projection()["google_benefit"]["key_registered"]
        await save("", 200)
        assert not config_settings.load_config().get(_KEY)
        assert _main(tmp_path, "config", "get", _KEY) == 0
        assert not capsys.readouterr().out.strip()
        await save(first, 200)
        assert _main(tmp_path, "config", "set", _KEY, "--clear") == 0
        assert not usage_control.projection()["google_benefit"]["key_registered"]
    finally:
        await app.shutdown()


_FAKE_AGY = """#!{python}
import json
import os
import sys

billing = json.loads({billing!r})
keys = sorted(name for name in os.environ if name.upper() in {{"GEMINI_API_KEY", "GOOGLE_API_KEY"}})
api = bool(keys) or "--settings" in sys.argv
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

def emit(**fields):
    print(json.dumps({{"jsonrpc": "2.0", **fields}}), flush=True)

for line in sys.stdin:
    message = json.loads(line)
    match message["method"]:
        case "initialize":
            emit(id=message["id"], result={{"protocolVersion": 1}})
        case "session/new":
            emit(id=message["id"], result={{"sessionId": "conv-google"}})
        case "session/set_config_option":
            emit(id=message["id"], result={{}})
        case "session/prompt":
            update = {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "状態: completed"}}}}
            emit(method="session/update", params={{"sessionId": "conv-google", "update": update}})
            emit(id=message["id"], result={{"stopReason": "end_turn"}})
"""

_BILLING: dict[str, dict[str, object]] = {
    "prepay_with_purchase": {"mode": "prepay", "benefit": 10.0, "purchased": 5.0},
    "prepay_without_purchase": {"mode": "prepay", "benefit": 10.0, "purchased": 0.0},
    "postpay": {"mode": "postpay", "benefit": 10.0, "purchased": 0.0},
    "billing_unknown": {"mode": None, "benefit": 10.0, "purchased": 0.0},
    "billing_mismatch": {"mode": "postpay", "benefit": 10.0, "purchased": 0.0, "account": "billing-other"},
    "benefit_expired": {"mode": "prepay", "benefit": 0.0, "purchased": 5.0},
}


def _permit_google_credits(*states: bool) -> None:
    store = usage_control.local_store()
    account = usage_permissions.Account("agy", antigravity_cli.USAGE_ACCOUNT)
    for credits in states:
        row = usage_allocation.Permission(
            account=usage_permissions.Permissions(account, subscription=True, credits=credits),
            connection_refs=("subscription",),
        )
        assert store.record_inputs(store.snapshot().revisions, permissions=(row,), observations=())


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
@pytest.mark.parametrize("billing", list(_BILLING))
async def test_google_benefit_never_launches_api(tmp_path: Path, monkeypatch, billing: str, revoked: bool):
    ledger = tmp_path / "ledger.jsonl"
    state: dict[str, object] = {"account": "billing-1", "benefit_account": "billing-1"} | _BILLING[billing]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "agy"
    fake.write_text(_FAKE_AGY.format(python=sys.executable, billing=json.dumps(state), ledger=str(ledger)), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(tmp_path / "agy-home"))
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "Gemini_Api_Key"):
        monkeypatch.setenv(name, "dummy-environment-key")
    assert _main(tmp_path, "config", "set", _KEY, "dummy-registered-key") == 0
    _permit_google_credits(*((True, False) if revoked else (True,)))
    projected = usage_control.projection()["google_benefit"]
    assert projected["key_registered"] and projected["credits_permitted"] is not revoked
    assert not projected["available"]
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("通常の作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.terminal:
                await asyncio.sleep(0.01)
    assert session.status == "completed"
    launches = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert launches == [{"api": False, "keys": []}]
