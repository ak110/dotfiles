from __future__ import annotations

import json
import pathlib
import time
from typing import cast

import platformdirs
import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config as config_module
from agent_toolkit._common import codex_models, usage_settings

_LEGACY_KEYS = ("high_tier_model", "medium_tier_model", "low_tier_model")

_DEFAULTS = {
    "orchestrate_model": "claude:opus[1m]/medium,codex:astra/high",
    "execute_model": "codex:astra/medium,claude:opus[1m]/medium,agy:gemini-4-neon/medium",
    "review_model": "codex:astra/medium,claude:sonnet[1m]/medium,agy:gemini-4-neon/medium",
    "review_fast_model": "codex:luna/medium,claude:haiku/medium,agy:gemini-4-hydrogen/medium",
    "chores_model": "codex:astra/medium,agy:gemini-4-neon/medium,claude:sonnet[1m]/low",
    "chores_fast_model": "codex:luna/medium,agy:gemini-4-hydrogen/medium,claude:haiku/low",
    "write_model": "agy:gemini-4-neon/medium",
}

_CONNECTION_KEYS = (
    "codex_payg_provider",
    "claude_payg_weekly_budget_usd",
    "codex_payg_weekly_budget_usd",
    "claude_code_mode",
)


@pytest.fixture(autouse=True)
def _isolate_platformdirs(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platformdirs, "user_config_dir", lambda _name, **_kwargs: str(tmp_path / "config"))
    monkeypatch.setattr(platformdirs, "user_state_dir", lambda _name, **_kwargs: str(tmp_path / "state"))
    monkeypatch.setattr(platformdirs, "user_data_dir", lambda _name, **_kwargs: str(tmp_path / "data"))
    for name in (
        *config_module.config_environment_variable_names(),
        *(f"AGENT_TOOLKIT_CONFIG_{key.upper()}" for key in _LEGACY_KEYS),
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        codex_models,
        "list_models",
        lambda: [
            {
                "model": "gpt-6-sol",
                "supportedReasoningEfforts": [{"reasoningEffort": value} for value in ("low", "medium", "high")],
            },
            {
                "model": "gpt-6-luna",
                "supportedReasoningEfforts": [{"reasoningEffort": effort} for effort in ("low", "medium", "xhigh")],
            },
            {"model": "gpt-5.6-terra", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]},
        ],
    )


def _main(tmp_path: pathlib.Path, *arguments: str) -> int:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(list(arguments), home=tmp_path)
    return cast(int, exc_info.value.code)


def _config_file(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "config" / "config.json"


def _write_config(tmp_path: pathlib.Path, values: dict[str, str]) -> pathlib.Path:
    path = _config_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values) + "\n", encoding="utf-8")
    return path


def _saved(tmp_path: pathlib.Path) -> dict[str, str]:
    return json.loads(_config_file(tmp_path).read_text(encoding="utf-8"))


@pytest.fixture(name="_isolate_serve_environment")
def _isolate_serve_environment_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AGENT_TOOLKIT_SERVE_HOST", "AGENT_TOOLKIT_SERVE_PORT"):
        monkeypatch.delenv(name, raising=False)


def zero_credit_cap() -> dict[str, str | int]:
    return {"limit": "0", "unit": "credit", "used": "0", "remainingPercent": 0, "resetsAt": int(time.time()) + 3600}


def observe_stopping_subscriptions() -> None:
    """接続を模した試験では、同梱分を超える支払いがないアカウントを使う。  pyfltr: allow-comment"""
    profile = {"account": "fixture", "billing_account": "fixture", "billing_observed_at": time.time()}
    usage_settings.record_metadata("claude", {**profile, "account_key": "fixture", "extra_usage_enabled": False})
    usage_settings.record_metadata("codex", {**profile, "individual_limit": zero_credit_cap()})


def permit_credits(monkeypatch: pytest.MonkeyPatch) -> None:
    """接続順を確かめる試験で、移行で引き継ぐ相手のないAPIクレジットをユーザーが許可した状態にする。  pyfltr: allow-comment"""
    observe_stopping_subscriptions()
    for engine in ("claude", "codex"):
        monkeypatch.setenv(config_module._config_env_name(f"{engine}_credits_permitted"), "true")
