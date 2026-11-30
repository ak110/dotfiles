from __future__ import annotations

import json
import re
import subprocess
import tomllib
from collections.abc import Mapping
from typing import Any

from agent_toolkit._atk import config
from agent_toolkit._common import host_homes, process_tree

SUBSCRIPTION_PROVIDER = "openai"
"""サブスクリプション（ChatGPTログイン）で使うprovider ID。"""

API_KEY_SUBSCRIPTION_DIAGNOSTIC = (
    "Codexの有効なアカウントがChatGPTログインではないため、subscription候補から除いた。"
    "APIキーのアカウントを従量課金で使う場合は`atk config set codex_payg_provider openai`、"
    "APIクレジットとして使う場合は`atk config set codex_credits_provider openai`を設定する"
)
"""ChatGPTログイン以外のアカウントでsubscriptionを除いたことを示す診断。"""

_PROVIDER_KEYS = {"credits": "codex_credits_provider", "payg": "codex_payg_provider"}
_CHATGPT_LOGIN_STATUS = "Logged in using ChatGPT"
"""`codex login status`がChatGPTログインを示す出力（Codex CLI 0.165.0の本体文字列で確認）。"""

_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def managed() -> bool:
    return config.connections_configured("codex")


def role_of(model_type: str | None) -> str:
    return "orchestrator" if model_type == "cli" else "delegate"


def _api_providers() -> dict[str, str]:
    providers = {kind: config.resolve_mutable_setting(key) for kind, key in _PROVIDER_KEYS.items()}
    if providers["credits"] and providers["credits"] == providers["payg"]:
        raise ValueError(
            f"codex_credits_providerとcodex_payg_providerに同じprovider ID（{providers['credits']}）を設定している。"
            "接続先とキーが別のproviderを`config.toml`へ定義し、それぞれへ設定する"
        )
    return {kind: provider for kind, provider in providers.items() if provider}


def provider_entries(role: str) -> tuple[tuple[str, str], ...]:
    api = _api_providers()
    entries: list[tuple[str, str]] = []
    for kind in config.connection_order("codex", role):
        provider = SUBSCRIPTION_PROVIDER if kind == "subscription" else api.get(kind)
        if provider:
            entries.append((kind, provider))
    return tuple(entries)


def provider_kind(provider: str | None, *, subscription_provider: str | None) -> str | None:
    if provider is None:
        return None
    if subscription_provider is not None and provider == subscription_provider:
        return "subscription"
    return next((kind for kind, value in _api_providers().items() if value == provider), None)


def outside_order(provider: str | None, role: str, *, subscription_provider: str | None) -> bool:
    if provider is None or not managed():
        return False
    kind = provider_kind(provider, subscription_provider=subscription_provider)
    return kind is None or kind not in config.connection_order("codex", role)


def subscription_provider_for(provider: str | None) -> str | None:
    if provider != SUBSCRIPTION_PROVIDER or SUBSCRIPTION_PROVIDER in _api_providers().values():
        return None
    return provider


def chatgpt_login(env: Mapping[str, str]) -> bool:
    """`codex login status`の公開出力から、有効なアカウントがChatGPTログインかを返す。"""
    try:
        result = process_tree.run_with_timeout(
            ["codex", "login", "status"],
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and _CHATGPT_LOGIN_STATUS in result.stdout + result.stderr


def orchestrator_providers(env: Mapping[str, str]) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...]]:
    entries = provider_entries("orchestrator")
    if not any(kind == "subscription" for kind, _ in entries) or chatgpt_login(env):
        return entries, ()
    return tuple(entry for entry in entries if entry[0] != "subscription"), (API_KEY_SUBSCRIPTION_DIAGNOSTIC,)


def provider_arguments(provider: str) -> list[str]:
    """`codex`へproviderを選ばせる公開オプション`-c model_provider=<ID>`を返す。"""
    return ["-c", f"model_provider={json.dumps(provider)}"]


def probe_definition_arguments(provider: str, env: Mapping[str, str]) -> list[str]:
    path = host_homes.codex_home(env) / "config.toml"
    try:
        loaded = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, tomllib.TOMLDecodeError:
        return []
    providers = loaded.get("model_providers")
    definition = providers.get(provider) if isinstance(providers, dict) else None
    if not isinstance(definition, dict):
        return []
    return ["-c", f"model_providers.{_toml_key(provider)}={_toml_value(definition)}"]


def _toml_key(key: str) -> str:
    return key if _BARE_KEY.fullmatch(key) else json.dumps(key)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_key(str(key))} = {_toml_value(item)}" for key, item in value.items()) + "}"
    raise ValueError(f"config.tomlのprovider定義に-cで渡せない値がある: {type(value).__name__}")
