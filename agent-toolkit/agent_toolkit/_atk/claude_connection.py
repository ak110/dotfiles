"""Claude会話の役割と利用可能な認証から、接続候補と隔離した環境を決める。  pyfltr: allow-comment

接続はサブスクリプション（`subscription`）、有限のAPIクレジット（`credits`）、従量課金API（`payg`）の3種別で、
認証をホストの設定の種別別env項目、従量課金の許可と週次上限を`claude_payg_weekly_budget_usd`が持つ。
使用順は役割別の固定規約（委譲先は`credits,subscription[,payg]`、オーケストレーターは`subscription[,payg]`。
週次枠が90%以上にひっ迫時はオーケストレーターで`payg`を先頭にする）。
認証を設定していない環境は、親環境と通常の認証解決を引き継ぐ`inherit`接続だけを使う。
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
from collections.abc import Mapping
from typing import TYPE_CHECKING

from agent_toolkit._atk import config_env, config_resolution, config_settings
from agent_toolkit._atk.config_resolution import connection_order, payg_budget_status
from agent_toolkit._atk.config_settings import CONNECTION_KINDS
from agent_toolkit._common import claude_connection as settings
from agent_toolkit._common import next_action
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._common.connection_limit import ConnectionKind as ManagedKind

AUTH_ENV = settings.AUTH_ENV
API_KINDS = settings.API_KINDS
Connection = settings.Connection
ConnectionKind = settings.ConnectionKind
clean_environment = settings.clean_environment
connection_environment = settings.connection_environment
connection_overrides = settings.connection_overrides
subscription_available = settings.subscription_available
isolation_keys = settings.isolation_keys

_API_AUTH_KEYS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_AWS_API_KEY",
    "ANTHROPIC_FOUNDRY_API_KEY",
    "ANTHROPIC_FOUNDRY_AUTH_TOKEN",
    *settings.PROVIDER_ENV,
)
"""API接続のenvファイルが値を持つ必要がある、認証または接続方式の変数。"""

CLI_CREDITS_EXCLUDED = (
    "APIクレジットはClaude CLIで起動する会話に使えないため、credits候補から除いた"
    "（APIクレジットの対象はClaude APIとClaude Agent SDK）"
)
"""`claude` CLIで起動する会話から`credits`を除いたことを示す診断。"""


@dataclasses.dataclass(frozen=True)
class Candidates:
    connections: tuple[Connection, ...]
    diagnostics: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    role: str = "delegate"

    def require_first(self) -> Connection:
        if not self.connections:
            reasons = "; ".join(self.diagnostics) or "利用可能な接続種別に認証が設定されていない"
            raise ValueError(
                f"Claude接続候補がありません。{reasons}。"
                "`claude auth login`または`atk config set claude_credits_env` / `claude_payg_env`と"
                "`claude_payg_weekly_budget_usd`を確認する"
            )
        return self.connections[0]


def has_api_auth(env: Mapping[str, str]) -> bool:
    return any(bool(env.get(name)) for name in _API_AUTH_KEYS)


def managed() -> bool:
    return config_resolution.connections_managed("claude")


def _api_env_file(kind: str) -> tuple[str | None, str | None]:
    key = f"claude_{kind}_env"
    path = config_env.reference(key)
    reason = "空、またはAPI認証・接続方式の変数に値が無い"
    try:
        values = settings.read_api_env_file(path)
        if not values:
            return None, None
    except FileNotFoundError:
        return None, None
    except OSError, ValueError:
        values = {}
        reason = "アクセスできない、またはKEY=VALUE形式が不正"
    # 認証も接続方式も持たないファイル（空、コメントだけ、キーが空の値）では、API接続がサブスクリプションの認証を
    # 隔離した上で認証に失敗するため、読めない場合と同じく候補から除く。
    if any(values.get(name) for name in _API_AUTH_KEYS):
        return path, None
    return None, next_action.with_next_action(
        f"設定{key}を使えません: {reason}",
        f"設定画面またはatk config set {key}で認証・接続方式を設定する。使わない場合は空にする",
    )


def payg_configured() -> bool:
    """週予算とは別に、従量課金の接続が設定済みかを返す。  pyfltr: allow-comment"""
    return managed() and _api_env_file("payg")[0] is not None


def isolation_env_files() -> tuple[str, ...]:
    return tuple(
        config_env.reference(key)
        for key in ("claude_credits_env", "claude_payg_env")
        if config_settings.raw_mutable_setting(key)
    )


def observation_connection() -> Connection:
    """起動の許可にかかわらず、追加課金の設定を読み取る認証環境だけを返す。  pyfltr: allow-comment"""
    if not config_resolution.connections_configured("claude"):
        return Connection("inherit")
    return Connection("subscription", isolation_env_files=isolation_env_files())


def configured_connection(kind: ManagedKind, *, env: Mapping[str, str] | None = None, interactive: bool = False) -> Connection:
    if kind in CONNECTION_KINDS and kind not in config_resolution.allocation_kinds("claude"):
        raise ValueError(Check.AUTHORITY.explain(config_resolution.ALLOCATION_DENIAL))
    isolation = isolation_env_files()
    if kind == "subscription":
        selected = Connection(kind, isolation_env_files=isolation)
        prepared = connection_environment(os.environ if env is None else env, selected)
        if subscription_available(prepared, isolation_keys=isolation_keys(selected)):
            return selected
        raise ValueError(Check.AUTHORITY.explain("claude auth loginでサブスクリプションへログインしてください。"))
    if kind not in API_KINDS:
        raise ValueError(Check.MISTAKE.explain(f"Claudeで指定できない接続です: {kind}"))
    if kind == "credits" and interactive:
        raise ValueError(
            Check.AUTHORITY.explain(
                "月次APIクレジットは対話起動に使えません。--printまたはClaude Agent SDKで利用してください。"
            )
        )
    if kind == "payg" and not payg_budget_status("claude").allowed:
        raise ValueError(
            Check.AUTHORITY.explain("Claudeの週予算が無効または上限に達しているため、従量課金では起動できません。")
        )
    file, warning = _api_env_file(kind)
    if file is None:
        raise ValueError(Check.AUTHORITY.explain(warning or f"atk config set claude_{kind}_envで認証を設定してください。"))
    return Connection(kind, file, isolation)


def candidates(
    role: str,
    *,
    env: Mapping[str, str] | None = None,
    cli: bool = False,
    payg_mode: config_resolution.PaygMode | None = None,
    orchestrator_prefer_payg: bool | None = None,
) -> Candidates:
    effective_mode = config_resolution.PAYG_MODE.get() if payg_mode is None else payg_mode
    if not managed():
        if effective_mode == "only":
            return Candidates((), ("payg: claude_payg_envが未設定のため利用できない",), (), role)
        return Candidates((Connection("inherit"),), role=role)
    order = connection_order("claude", role, payg_mode=effective_mode, orchestrator_prefer_payg=orchestrator_prefer_payg)
    warnings: list[str] = []
    diagnostics: list[str] = []
    api_files: dict[str, str] = {}
    for kind in ("credits", "payg"):
        path, warning = _api_env_file(kind)
        if path:
            api_files[kind] = path
        if warning and kind in order:
            warnings.append(warning)
    if effective_mode != "exclude" and "payg" in api_files and "payg" not in order:
        budget = payg_budget_status("claude")
        if budget.budget_usd is not None and budget.budget_usd > 0:
            diagnostics.append(
                f"payg: 今週の推定使用額(${budget.used_usd:.2f})が上限(${budget.budget_usd:.2f})に達しているため除外"
            )
    # サブスクリプションの起動環境からは、設定したAPI環境ファイルが与える変数も除く。
    isolation = isolation_env_files()
    connections: list[Connection] = []
    for kind in order:
        if kind == "subscription":
            selected = Connection("subscription", isolation_env_files=isolation)
            subscription_env = env
            subscription_isolation_keys = AUTH_ENV
            if isolation:
                subscription_env = connection_environment(os.environ if env is None else env, selected)
                subscription_isolation_keys = settings.isolation_keys(selected)
            if subscription_available(subscription_env, isolation_keys=subscription_isolation_keys):
                connections.append(selected)
            else:
                diagnostics.append("subscription: claude auth loginでサブスクリプションへログインする")
        elif kind == "credits" and cli:
            if "credits" in api_files:
                warnings.append(CLI_CREDITS_EXCLUDED)
        elif kind in api_files:
            connections.append(Connection(kind, api_files[kind], isolation))
    if not connections and config_resolution.allocation_kinds("claude") != {"payg", "subscription", "credits"}:
        diagnostics.append(config_resolution.ALLOCATION_DENIAL)
    return Candidates(tuple(connections), (*warnings, *diagnostics), tuple(warnings), role)


def outside_order(kind: str | None, role: str) -> bool:
    if kind == settings.LEGACY_API_KIND or not managed():
        return False
    return (kind == "inherit" or kind in CONNECTION_KINDS) and not config_resolution.in_connection_order("claude", kind, role)


def apply_current_settings(
    connection: Connection, *, role: str = "delegate", env: Mapping[str, str] | None = None, cli: bool = False
) -> Connection:
    if connection.kind == settings.LEGACY_API_KIND:
        for kind, name in config_settings.CLAUDE_ENV_FILENAMES.items():
            if (
                connection.api_env_file
                and pathlib.Path(connection.api_env_file).absolute() == config_settings.config_dir() / name
            ):
                connection = dataclasses.replace(connection, kind=kind)
                break
        else:
            return candidates(role, env=env, cli=cli).require_first()
    if (cli and connection.kind == "credits") or outside_order(connection.kind, role):
        return candidates(role, env=env, cli=cli).require_first()
    if connection.kind not in {"subscription", *API_KINDS}:
        return connection
    paths = tuple(dict.fromkeys((*connection.isolation_env_files, *isolation_env_files())))
    if connection.kind in API_KINDS:
        path, _ = _api_env_file(connection.kind)
        if path is None:
            return candidates(role, env=env, cli=cli).require_first()
        return dataclasses.replace(connection, api_env_file=path, isolation_env_files=paths)
    return dataclasses.replace(connection, isolation_env_files=paths)
