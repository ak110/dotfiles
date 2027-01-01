from __future__ import annotations

import json
import re
import subprocess
import tomllib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from agent_toolkit._atk import config, config_resolution, config_values
from agent_toolkit._common import host_homes, process_tree
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._common.connection_limit import ConnectionKind

SUBSCRIPTION_PROVIDER = "openai"

API_KEY_SUBSCRIPTION_DIAGNOSTIC = (
    "Codexの有効なアカウントがChatGPTログインではないため、subscription候補から除いた。"
    "APIキーのアカウントを従量課金で使う場合は`atk config set codex_payg_provider openai`、"
    "APIクレジットとして使う場合は`config.toml`へ専用プロバイダーを定義し、"
    "`atk config set codex_credits_provider <プロバイダーID>`を設定する"
)

_PROVIDER_KEYS: dict[ConnectionKind, str] = {"credits": "codex_credits_provider", "payg": "codex_payg_provider"}
_CHATGPT_LOGIN_STATUS = "Logged in using ChatGPT"
"""`codex login status`がChatGPTログインを示す出力（Codex CLI 0.165.0の本体文字列で確認）。
pyfltr: allow-comment(外部制約)
"""

_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def managed() -> bool:
    return config.connections_managed("codex")


def role_of(model_type: str | None) -> config_resolution.ConnectionRole:
    if model_type == "cli":
        return "cli"
    if model_type == "orchestrate":
        return "orchestrate"
    return "delegate"


def _conflicts() -> dict[str, str]:
    return config_values.provider_conflicts({key: config.resolve_mutable_setting(key) for key in _PROVIDER_KEYS.values()})


def _api_providers() -> dict[ConnectionKind, str]:
    providers = {kind: config.resolve_mutable_setting(key) for kind, key in _PROVIDER_KEYS.items()}
    conflicts = _conflicts()
    # `openai`だけの重なりは、保存済みの環境の自動の選択を止めない。明示の指定と新しい保存だけを断る。
    # pyfltr: allow-comment(判断の理由)
    if conflicts.keys() == set(_PROVIDER_KEYS.values()):
        raise ValueError(Check.AUTHORITY.explain(conflicts[_PROVIDER_KEYS["credits"]]))
    return {kind: provider for kind, provider in providers.items() if provider}


def provider_entries(
    role: str, *, payg_mode: config_resolution.PaygMode | None = None, cli: bool = False
) -> tuple[tuple[ConnectionKind, str], ...]:
    """`cli`はCLIで動く会話に使い、ClaudeのCLIと同じくクレジットを除く。 pyfltr: allow-comment(判断の理由)"""
    api = _api_providers()
    entries: list[tuple[ConnectionKind, str]] = []
    for kind in config.connection_order("codex", role, payg_mode=payg_mode):
        if kind == "credits" and cli:
            continue
        provider = SUBSCRIPTION_PROVIDER if kind == "subscription" else api.get(kind)
        if provider:
            entries.append((kind, provider))
    return tuple(entries)


def configured_provider(kind: str) -> str:
    if kind not in {"subscription", "credits", "payg"}:
        raise ValueError(Check.MISTAKE.explain(f"Codexで指定できない接続です: {kind}"))
    return _configured_provider(kind)


def _configured_provider(kind: ConnectionKind) -> str:
    if kind not in config_resolution.allocation_kinds("codex"):
        raise ValueError(Check.AUTHORITY.explain(config_resolution.ALLOCATION_DENIAL))
    if kind == "subscription":
        return SUBSCRIPTION_PROVIDER
    if kind == "payg":
        if not config.payg_budget_status("codex").allowed:
            raise ValueError(
                Check.AUTHORITY.explain("Codexの週予算が無効または上限に達しているため、従量課金では起動できません。")
            )
        key = "codex_payg_provider"
    else:
        key = "codex_credits_provider"
    if not (provider := config.resolve_mutable_setting(key)):
        raise ValueError(Check.AUTHORITY.explain(f"atk config set {key}で専用プロバイダーを指定してください。"))
    if kind == "credits" and (conflict := _conflicts().get(key)):
        raise ValueError(Check.AUTHORITY.explain(conflict))
    return provider


def recorded_explicit_kind(provider: str | None, subscription_provider: str | None) -> ConnectionKind | None:
    if (
        provider
        and provider not in {SUBSCRIPTION_PROVIDER, config.resolve_mutable_setting("codex_payg_provider")}
        and provider == config.resolve_mutable_setting("codex_credits_provider")
    ):
        return "credits"
    return provider_kind(provider, subscription_provider=subscription_provider)


def provider_kind(provider: str | None, *, subscription_provider: str | None) -> ConnectionKind | None:
    if provider is None:
        return None
    if subscription_provider is not None and provider == subscription_provider:
        return "subscription"
    return next((kind for kind, value in _api_providers().items() if value == provider), None)


def outside_order(provider: str | None, role: str, *, subscription_provider: str | None, cli: bool = False) -> bool:
    if not managed():
        return False
    kind = provider_kind(provider, subscription_provider=subscription_provider)
    return kind is None or (cli and kind == "credits") or not config_resolution.in_connection_order("codex", kind, role)


def subscription_provider_for(provider: str | None) -> str | None:
    if provider != SUBSCRIPTION_PROVIDER or SUBSCRIPTION_PROVIDER in _api_providers().values():
        return None
    return provider


def subscription_environment(env: Mapping[str, str]) -> dict[str, str]:
    result = dict(env)
    for key in (
        "CODEX_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_IDENTITY_TOKEN_FILE",
        "OPENAI_IDENTITY_PROVIDER_ID",
    ):
        result.pop(key, None)
    return result


def _login_status(env: Mapping[str, str], executable: str) -> str:
    try:
        result = process_tree.run_with_timeout(
            [executable, "login", "status"],
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
    except OSError, subprocess.TimeoutExpired:
        return ""
    return result.stdout + result.stderr if result.returncode == 0 else ""


def chatgpt_login(env: Mapping[str, str], *, executable: str = "codex") -> bool:
    return _CHATGPT_LOGIN_STATUS in _login_status(env, executable)


def api_key_login(env: Mapping[str, str], *, executable: str = "codex") -> bool:
    status = _login_status(env, executable)
    return "API key configured" in status or "Logged in using an API key" in status


def orchestrator_providers(
    env: Mapping[str, str], *, role: str = "cli", payg_mode: config_resolution.PaygMode | None = None
) -> tuple[tuple[tuple[ConnectionKind, str], ...], tuple[str, ...]]:
    entries = provider_entries(role, payg_mode=payg_mode, cli=True)
    if not any(kind == "subscription" for kind, _ in entries) or chatgpt_login(env):
        return entries, ()
    return tuple(entry for entry in entries if entry[0] != "subscription"), (API_KEY_SUBSCRIPTION_DIAGNOSTIC,)


def provider_arguments(provider: str) -> list[str]:
    return ["-c", f"model_provider={json.dumps(provider)}"]


def provider_definition(provider: str, env: Mapping[str, str]) -> dict[str, Any]:
    path = host_homes.codex_home(env) / "config.toml"
    try:
        loaded = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, tomllib.TOMLDecodeError:
        return {}
    providers = loaded.get("model_providers")
    definition = providers.get(provider) if isinstance(providers, dict) else None
    return definition if isinstance(definition, dict) else {}


def independent_api_auth(provider: dict[str, Any], env: Mapping[str, str]) -> bool:
    if provider.get("requires_openai_auth", False):
        return False
    env_key = provider.get("env_key")
    if isinstance(env_key, str) and env.get(env_key):
        return True
    if provider.get("experimental_bearer_token"):
        return True
    headers = provider.get("http_headers")
    if isinstance(headers, dict) and any(key.lower() == "authorization" and value for key, value in headers.items()):
        return True
    env_headers = provider.get("env_http_headers")
    return isinstance(env_headers, dict) and any(
        key.lower() == "authorization" and isinstance(value, str) and env.get(value) for key, value in env_headers.items()
    )


def probe_definition_arguments(provider: str, env: Mapping[str, str]) -> list[str]:
    if not (definition := provider_definition(provider, env)):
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
    raise ValueError(Check.MISTAKE.explain(f"config.tomlのプロバイダー定義に-cで渡せない値がある: {type(value).__name__}"))
