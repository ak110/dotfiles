from __future__ import annotations

import ipaddress
import json
import math
import pathlib
import re
import socket
from collections.abc import Mapping
from typing import Literal, TypedDict

from agent_toolkit._atk.config_descriptions import setting_format
from agent_toolkit._atk.config_keys import (
    ACCOUNT_SETTING_KEYS,
    OPENCODE_MODEL_PATTERN,
    PAYG_ACCOUNT_KEYS,
    PAYG_BUDGET_KEYS,
    PAYG_ROW_ENGINES,
    PROVIDER_KEYS,
    SERVE_HOSTS_KEYS,
    SETTING_CHOICES,
    STAGE_MODEL_PATTERN,
)
from agent_toolkit._common import env_values, payg_budget, usage_settings
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_repositories


def provider_conflicts(providers: Mapping[str, str]) -> dict[str, str]:
    credit, payg = providers.get("codex_credits_provider"), providers.get("codex_payg_provider")
    advice = "接続先とキーが別のプロバイダーを`config.toml`へ定義し、それぞれへ設定する"
    if credit and credit == payg:
        reason = f"codex_credits_providerとcodex_payg_providerに同じプロバイダーID（{credit}）を設定している。{advice}"
        return {"codex_credits_provider": reason, "codex_payg_provider": reason}
    if credit == "openai":
        return {
            "codex_credits_provider": "codex_credits_providerに、サブスクリプションと同じopenaiを設定している。"
            f"APIキーを従量課金で使うなら、codex_payg_providerへopenaiを設定する。APIクレジットなら、{advice}"
        }
    return {}


def validate_stage_model_candidates(value: str, *, key: str = "") -> None:
    allow_opencode = key not in ("orchestrate_model", "orchestrate_models")
    for candidate in value.split(","):
        if STAGE_MODEL_PATTERN.fullmatch(candidate):
            continue
        if (
            allow_opencode
            and candidate.startswith("opencode:")
            and OPENCODE_MODEL_PATTERN.fullmatch(candidate.removeprefix("opencode:"))
        ):
            continue
        formats = "<claude|codex|agy>:<model>[/<effort>]"
        if allow_opencode:
            formats += "、opencode:<provider>/<model>[@<effort>]"
        target = f"{key}は" if key else ""
        raise ValueError(Check.MISTAKE.explain(f"受理可能書式: {target}{formats}（複数候補はASCIIカンマ区切り）"))


type ConcurrencySetting = tuple[Literal["absolute", "factor"], float]


def parse_agents_concurrency(value: str) -> ConcurrencySetting | None:
    text = value.strip()
    if text == "off":
        return None
    if text.endswith("x"):
        try:
            factor = float(text[:-1])
        except ValueError as error:
            raise ValueError(Check.MISTAKE.explain("係数は正の数で指定する")) from error
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError(Check.MISTAKE.explain("係数は正の数で指定する"))
        return "factor", factor
    if text.isdecimal():
        try:
            absolute = float(int(text))
        except (ValueError, OverflowError) as error:
            raise ValueError(Check.MISTAKE.explain("並行数を表せる範囲の整数で指定する")) from error
        if absolute >= 1:
            return "absolute", absolute
    raise ValueError(Check.MISTAKE.explain("受理可能書式: 論理CPU数への係数（例: 1.5x）、1以上の整数（絶対値）、off（無効化）"))


class OpsSource(TypedDict):
    name: str
    repo: str
    argv: list[str]


def parse_ops_sources(value: str) -> list[OpsSource]:
    try:
        sources = json.loads(value)
    except ValueError as error:
        raise ValueError(Check.MISTAKE.explain(setting_format("ops_sources"))) from error
    if not isinstance(sources, list):
        raise ValueError(Check.MISTAKE.explain(setting_format("ops_sources")))
    names = {"process-loop", "serve", "agents-server.log", "update-dotfiles.log", "sync-report.json", "update-failures.json"}
    for source in sources:
        if not isinstance(source, dict) or set(source) != {"name", "repo", "argv"}:
            raise ValueError(Check.MISTAKE.explain(setting_format("ops_sources")))
        name, repo, argv = source["name"], source["repo"], source["argv"]
        if not isinstance(name, str) or not name.strip() or name in names or not isinstance(repo, str) or not repo.strip():
            raise ValueError(Check.MISTAKE.explain(setting_format("ops_sources")))
        if not isinstance(argv, list) or not argv or any(not isinstance(s, str) or not s or "\0" in s for s in argv):
            raise ValueError(Check.MISTAKE.explain(setting_format("ops_sources")))
        names.add(name)
    return sources


def account_identifier(engine: str, raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip() or raw.startswith(("unknown", "local")):
        return None
    return f"{engine}:{raw}"


def _account_row_keys(engine: str, identifier: str) -> tuple[str, ...] | None:
    if payg_engine := PAYG_ROW_ENGINES.get(engine):
        valid = bool(identifier) and payg_budget.parse_account(identifier) == identifier
        return (payg_budget.budget_setting_key(payg_engine),) if valid else None
    if engine not in ACCOUNT_SETTING_KEYS or account_identifier(engine, identifier) is None:
        return None
    return ACCOUNT_SETTING_KEYS[engine]


def parse_account_settings(value: str, *, keep_unknown: bool = False) -> dict[str, dict[str, str]]:
    """共有設定はバージョンの異なる端末が読み書きするため、新しいバージョンが足したエンジンの行とキーを検査せずに保ち、書き戻しても消さな
    い（共有設定の最上位の未知のキーを読み飛ばすのと同じ扱い）。 pyfltr: allow-comment(判断の理由)
    """
    try:
        table = json.loads(value)
    except ValueError as error:
        raise ValueError(Check.MISTAKE.explain(f"JSONとして読めない: {error}")) from error
    if not isinstance(table, dict):
        raise ValueError(Check.MISTAKE.explain(setting_format("account_settings")))
    parsed: dict[str, dict[str, str]] = {}
    for account, row in table.items():
        engine, separator, identifier = account.partition(":")
        if keep_unknown and engine not in ACCOUNT_SETTING_KEYS | PAYG_ROW_ENGINES and separator and isinstance(row, dict):
            parsed[account] = dict(row)
            continue
        if (keys := _account_row_keys(engine, identifier)) is None:
            raise ValueError(
                Check.MISTAKE.explain(
                    f"アカウントの行のキーが不正である: {account}（codex:<識別子>か<engine>-payg:<アカウント名>で指定する）"
                )
            )
        if not isinstance(row, dict):
            raise ValueError(Check.MISTAKE.explain(f"{account}の行はJSONオブジェクトで指定する"))
        for key, setting in row.items():
            if key not in keys:
                if keep_unknown:
                    continue
                raise ValueError(
                    Check.MISTAKE.explain(f"{account}の行に置けないキーである: {key}（{', '.join(keys)}だけを置ける）")
                )
            if not isinstance(setting, str):
                raise ValueError(Check.MISTAKE.explain(f"{account}の{key}は文字列で指定する"))
            if keep_unknown and key in SETTING_CHOICES:
                continue
            validate_mutable_setting(key, setting)
        if row:
            parsed[account] = dict(row)
    return parsed


def parse_private_terms(value: str) -> tuple[str, ...]:
    try:
        terms = json.loads(value)
    except ValueError:
        terms = None
    if not isinstance(terms, list) or not all(isinstance(term, str) and term.strip() for term in terms):
        raise ValueError(Check.MISTAKE.explain("非公開の語は空でない文字列のJSON配列で指定してください"))
    return tuple(dict.fromkeys(terms))


def _is_host(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        labels = value.removesuffix(".").split(".")
        return (
            len(value) <= 253
            and not labels[-1].isdecimal()
            and all(re.fullmatch(r"(?!-)[\w-]{1,63}(?<!-)", label) for label in labels)
        )
    return True


def validate_mutable_setting(key: str, value: str, *, stored: bool = False) -> None:
    if key in env_values.GEMINI_KEYS:
        if (
            value == env_values.MASK
            or value.startswith(env_values.OBFUSCATED_PREFIX)
            or any(char.isspace() or not char.isprintable() for char in value)
        ):
            raise ValueError(Check.MISTAKE.explain("Gemini APIキーは新しいキー1つ、または削除する場合は空欄を指定してください"))
    elif key in env_values.SETTING_FILES:
        names = env_values.parse(value).keys()
        if key == env_values.X_API_KEY and not stored and names - {env_values.X_TOKEN_VARIABLE}:
            raise ValueError(
                Check.MISTAKE.explain(
                    f"使える名前は{env_values.X_TOKEN_VARIABLE}だけです（例: {env_values.X_TOKEN_VARIABLE}=<値>）"
                )
            )
    elif key == env_values.PROTECTED_ENV_NAMES:
        env_values.parse_names(value)
    elif key == env_values.PROTECTED_VALUES:
        env_values.parse_protected(value)
    elif key in SETTING_CHOICES:
        if value not in SETTING_CHOICES[key]:
            raise ValueError(Check.MISTAKE.explain(f"受理可能値: {setting_format(key)}"))
    elif key in PAYG_BUDGET_KEYS:
        payg_budget.parse_budget(value)
    elif key in PAYG_ACCOUNT_KEYS:
        payg_budget.parse_account(value)
    elif key == "account_settings":
        parse_account_settings(value, keep_unknown=stored)
    elif key in PROVIDER_KEYS:
        if any(char.isspace() or char == "," for char in value):
            raise ValueError(
                Check.MISTAKE.explain("config.tomlのプロバイダーID 1つ（空白とカンマを含まない）、または空文字列で指定する")
            )
    elif key == "serve_host":
        if not value.strip() or (not stored and not _is_host(value)):
            raise ValueError(
                Check.MISTAKE.explain("ホスト名（例: localhost）かIPアドレス（例: 127.0.0.1、::1）を、前後の空白なしで指定する")
            )
    elif key == "serve_port":
        diagnostic = "1から65535までの整数で指定する"
        if not value.isdecimal():
            raise ValueError(Check.MISTAKE.explain(diagnostic))
        try:
            number = int(value)
        except ValueError as error:
            raise ValueError(Check.MISTAKE.explain(diagnostic)) from error
        if not 1 <= number <= 65535:
            raise ValueError(Check.MISTAKE.explain(diagnostic))
    elif key in SERVE_HOSTS_KEYS:
        if (own := socket.gethostname()) in parse_remote_hosts(value) and not stored:
            raise ValueError(Check.MISTAKE.explain(f"このホスト自身（{own}）を除き、ほかのホストだけを指定する"))
    elif key == "repositories":
        config_repositories.parse_local(value)
    elif key == "agents_concurrency":
        parse_agents_concurrency(value)
    elif key == "glatasks_url":
        if value and not re.fullmatch(r"https?://\S+", value.strip()):
            raise ValueError(Check.MISTAKE.explain("http://またはhttps://で始まるURL、または空欄を指定する"))
    elif key == "glatasks_list_name":
        if "\n" in value or "\r" in value:
            raise ValueError(Check.MISTAKE.explain("改行を含まないリスト名、または空欄を指定する"))
    elif key in ("entra_tenant_id", "entra_client_id"):
        if not re.fullmatch(r"[A-Za-z0-9.-]*", value):
            raise ValueError(Check.MISTAKE.explain("Entra IDの画面に出るIDを1つ、または空欄を指定する"))
    elif key == "entra_certificate_file":
        if value and (not value.isprintable() or not pathlib.Path(value).expanduser().is_absolute()):
            raise ValueError(Check.MISTAKE.explain("絶対パスか~/で始まるファイルのパス、または空欄を指定する"))
    elif key == "ops_sources":
        parse_ops_sources(value)
    elif key == "private_terms":
        parse_private_terms(value)
    elif key in usage_settings.STAGE_MODEL_KEYS and not value:
        return
    else:
        validate_stage_model_candidates(value, key=key)


def parse_remote_hosts(value: str) -> tuple[str, ...]:
    try:
        hosts = json.loads(value)
    except ValueError as error:
        raise ValueError(
            Check.MISTAKE.explain('SSH接続先名のJSON文字列配列で指定する（例: ["remote-host"]、空配列も可）')
        ) from error
    if not isinstance(hosts, list) or any(not isinstance(host, str) or not host.strip() for host in hosts):
        raise ValueError(Check.MISTAKE.explain("空でないSSH接続先名のJSON文字列配列で指定する（空配列も可）"))
    return tuple(hosts)
