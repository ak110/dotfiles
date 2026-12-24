"""runnerの担当へ、頼んだ側の環境のうちDBに残さない値を渡す規則。  pyfltr: allow-comment

値は起動した側がrunnerへ直接渡し、DBには名前だけを残す。
Claudeの課金先を決める値は、ない時に別の課金先へ黙って替わるため、`required`にも名前を残し、値なしで会話を動かさない。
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
)

SETTINGS = "--settings"
"""起動引数`--settings`のJSONを、環境変数と並べて渡す時の名前。  pyfltr: allow-comment"""
MISSING = "missing_credentials"
"""値がないために断った返答の印。値を持つ側が送り直せるかの判定に使う。  pyfltr: allow-comment"""
_OAUTH = "CLAUDE_CODE_OAUTH_TOKEN"
_CREDENTIAL_WORDS = frozenset({"auth", "authorization", "cookie", "cookies", "credential", "credentials", "jwt", "pass", "pat"})
_PLAIN_NAMES = frozenset({"PWD", "OLDPWD", "SSH_AUTH_SOCK"})


def without_agent(environment: Mapping[str, str]) -> dict[str, str]:
    """runnerの担当の印と、担当の接続（従量課金など）が足した認証を除いた環境を返す。  pyfltr: allow-comment

    課金の接続を設定したホストでは、担当の接続が環境変数の認証を必ず置き換えるので、担当の中の認証は次に起動する担当へ渡さない。
    設定していないホストでは、環境変数の認証がそのまま課金先になるので残す。
    オーケストレーターの`atk`は担当の印を外して起動し直されるため、起動し直した会話がrunnerの担当かでも見分ける。
    """
    rerun_caller = environment.get(delegated_session.RERUN_CALLER)
    in_runner = agents_db.AGENT_ENV in environment or rerun_caller is not None and agents_db.seat(rerun_caller) is not None
    removed = {agents_db.AGENT_ENV, agents_db.RUN_ENV, agents_db.REPLACES_ENV}
    if in_runner and claude_settings.managed():
        removed |= _authentication_names()
    return {name: value for name, value in environment.items() if name not in removed}


def _authentication_names() -> frozenset[str]:
    return claude_connection.api_environment_keys(claude_settings.isolation_env_files())


def split(caller: runtime_environment.CallerContext) -> tuple[dict[str, Any], dict[str, str]]:
    """DBへ残す呼出元の情報と、残さずrunnerへ直接渡す値を返す。  pyfltr: allow-comment

    runnerの担当の中の認証は、`without_agent`で除いて子の接続を選び直す。
    """
    environment = without_agent(caller.environment)
    mcp_environment.strip_conversation_context(environment)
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
    """起動の時に残さなかった値のうち、続きを頼む側が持つものを返す。  pyfltr: allow-comment"""
    names = saved.get("withheld", ())
    values = {name: environment[name] for name in names if environment.get(name)}
    if SETTINGS in names and caller is not None and (settings := split(caller)[1].get(SETTINGS)) is not None:
        values[SETTINGS] = settings
    return values


def lost(saved: Mapping[str, Any], caller: runtime_environment.CallerContext, withheld: Mapping[str, str]) -> list[str]:
    """前の会話か親の課金先を決めた値のうち、新しい会話を頼む側が持たないものの名前を返す。  pyfltr: allow-comment

    接続を設定したホストでは、子の接続を設定から選び直すため、値を要しない。
    """
    if claude_settings.managed():
        return []
    missing = required(saved).difference(withheld)
    if SETTINGS in missing and _names_authentication(caller):
        missing -= {SETTINGS}
    return sorted(missing)


def _names_authentication(caller: runtime_environment.CallerContext) -> bool:
    """設定ファイルが課金先を決めるかを返す。担当のClaudeは、受けたJSONをファイルにして持つ。  pyfltr: allow-comment"""
    settings = _settings(caller)
    if settings is None or settings.startswith("{"):
        return False
    try:
        return _authenticates(_parsed(pathlib.Path(settings).read_text(encoding="utf-8")))
    except OSError, UnicodeError:
        return False


def _plain_routing(name: str) -> bool:
    """課金先の指定のうち、秘匿値を含まない名前かを返す。DBに残し、落ちた後の再開でも使う。  pyfltr: allow-comment"""
    return name.endswith(("_MODEL", "_REGION")) or name.startswith(("CLAUDE_CODE_USE_", "CLAUDE_CODE_SKIP_"))


def _selected_authentication(environment: Mapping[str, str]) -> frozenset[str]:
    """環境変数で課金先を決める名前を返す。AWSの資格情報は、AWSの接続を選んだ時だけ含める。  pyfltr: allow-comment"""
    if any(environment.get(name) for name in claude_connection.PROVIDER_ENV):
        return claude_connection.AUTH_ENV
    return frozenset(name for name in claude_connection.AUTH_ENV if not name.startswith("AWS_"))


def _settings(caller: runtime_environment.CallerContext) -> str | None:
    """`--settings`のJSONか、絶対パスを返す。  pyfltr: allow-comment

    担当のClaudeへ渡した一時の設定は担当の終わりに消えるため、認証のコマンドを持つ時は中身を返す。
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
    """名前か値の形から資格情報かを返す。誤って当たっても、DBに残らないだけである。  pyfltr: allow-comment"""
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
