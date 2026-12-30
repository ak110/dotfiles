"""Claudeの課金先を決める値は、ない時に別の課金先へ黙って替わるため、`required`にも名前を残し、値なしで会話を動
かさない。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping
from typing import Any

from agent_toolkit._atk import claude_connection as claude_settings
from agent_toolkit._common import (
    agents_db,
    claude_connection,
    delegated_session,
    diagnostic_redaction,
    env_values,
    mcp_environment,
    runtime_environment,
    state_paths,
    wi_origin,
)

SETTINGS = "--settings"
MISSING = "missing_credentials"
_OAUTH = "CLAUDE_CODE_OAUTH_TOKEN"
_CREDENTIAL_WORDS = frozenset({"auth", "authorization", "cookie", "cookies", "credential", "credentials", "jwt", "pass", "pat"})
_PLAIN_NAMES = frozenset({"PWD", "OLDPWD", "SSH_AUTH_SOCK"})


def without_agent(environment: Mapping[str, str]) -> dict[str, str]:
    """課金の接続を設定したホストでは、担当の接続が環境変数の認証を必ず置き換えるので、担当の中の認証は次に起動する担当
    へ渡さない。 pyfltr: allow-comment(判断の理由)
    """
    rerun_caller = environment.get(delegated_session.RERUN_CALLER)
    in_runner = agents_db.AGENT_ENV in environment or rerun_caller is not None and agents_db.seat(rerun_caller) is not None
    removed = agents_db.RUNNER_ENV_NAMES
    if in_runner and claude_settings.managed():
        removed |= _authentication_names()
    return {name: value for name, value in environment.items() if name not in removed}


def _authentication_names() -> frozenset[str]:
    return claude_connection.api_environment_keys(claude_settings.isolation_env_files())


def split(caller: runtime_environment.CallerContext) -> tuple[dict[str, Any], dict[str, str]]:
    environment = without_agent(caller.environment)
    mcp_environment.strip_conversation_context(environment)
    if work := wi_origin.current(caller.environment):
        environment[delegated_session.WI_SOURCE_ENV] = work
    managed = claude_settings.managed()
    keys = _authentication_names()
    withheld = {
        name: value
        for name, value in environment.items()
        if value and (name in keys and not _plain_routing(name) or _is_credential(name, value))
    }
    kept = {name: value for name, value in environment.items() if name not in withheld}
    needed = {name for name in withheld if name == _OAUTH or not managed and name in _selected_authentication(environment)}
    settings = _settings(caller)
    if settings is not None and settings.startswith("{"):
        value = _parsed(settings)
        if "env" in value or "apiKeyHelper" in value:
            withheld[SETTINGS] = settings
            if not managed and _authenticates(value):
                needed.add(SETTINGS)
            settings = None
    payload = {
        "environment": kept,
        "cwd": str(caller.cwd),
        "parent_settings": settings,
        "withheld": sorted(withheld),
        "required": sorted(needed),
    }
    return payload, withheld


def required(saved: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(saved.get("required", ()))


def resupplied(
    saved: Mapping[str, Any], environment: Mapping[str, str], caller: runtime_environment.CallerContext | None
) -> dict[str, str]:
    names = saved.get("withheld", ())
    values = {name: environment[name] for name in names if environment.get(name)}
    if SETTINGS in names and caller is not None and (settings := split(caller)[1].get(SETTINGS)) is not None:
        values[SETTINGS] = settings
    return values


def lost(saved: Mapping[str, Any], caller: runtime_environment.CallerContext, withheld: Mapping[str, str]) -> list[str]:
    if claude_settings.managed():
        return []
    missing = required(saved).difference(withheld)
    if SETTINGS in missing and _names_authentication(caller):
        missing -= {SETTINGS}
    return sorted(missing)


def _names_authentication(caller: runtime_environment.CallerContext) -> bool:
    settings = _settings(caller)
    if settings is None or settings.startswith("{"):
        return False
    try:
        return _authenticates(_parsed(pathlib.Path(settings).read_text(encoding="utf-8")))
    except OSError, UnicodeError:
        return False


def _plain_routing(name: str) -> bool:
    return name.endswith(("_MODEL", "_REGION")) or name.startswith(("CLAUDE_CODE_USE_", "CLAUDE_CODE_SKIP_"))


def _selected_authentication(environment: Mapping[str, str]) -> frozenset[str]:
    if any(environment.get(name) for name in claude_connection.PROVIDER_ENV):
        return claude_connection.AUTH_ENV
    return frozenset(name for name in claude_connection.AUTH_ENV if not name.startswith("AWS_"))


def _settings(caller: runtime_environment.CallerContext) -> str | None:
    """担当のClaudeへ渡した一時の設定は担当の終わりに消えるため、認証のコマンドを持つ時は中身を返す。
    pyfltr: allow-comment(判断の理由)
    """
    settings = (caller.parent_settings or "").lstrip()
    if not settings or settings.startswith("{"):
        return settings or None
    path = pathlib.Path(settings)
    path = path if path.is_absolute() else caller.cwd / path
    if path.is_relative_to(state_paths.state_dir()):
        try:
            content = path.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            return str(path)
        if _parsed(content).get("apiKeyHelper"):
            return content.lstrip()
    return str(path)


def _parsed(settings: str) -> dict[str, Any]:
    try:
        value = json.loads(settings)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _authenticates(settings: Mapping[str, Any]) -> bool:
    environment = settings.get("env")
    names = environment if isinstance(environment, dict) else {}
    return bool(settings.get("apiKeyHelper")) or not (claude_connection.AUTH_ENV | {_OAUTH}).isdisjoint(names)


def _is_credential(name: str, value: str) -> bool:
    lowered = name.casefold()
    return (
        name not in _PLAIN_NAMES
        and (
            f"_{lowered}".endswith(mcp_environment.CREDENTIAL_SUFFIXES)
            or env_values.secret(name)
            or lowered.endswith(("passwd", "pwd", "passphrase"))
            or not _CREDENTIAL_WORDS.isdisjoint(lowered.split("_"))
        )
    ) or diagnostic_redaction.redact_secrets(value) != value
