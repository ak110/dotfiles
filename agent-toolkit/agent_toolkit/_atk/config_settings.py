from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import os
import pathlib
import re
import sys
from collections.abc import Generator, Mapping
from typing import Any

lazy import platformdirs

from agent_toolkit._common import (
    codex_models,
    env_values,
    file_lock,
    payg_budget,
    private_notes,
    runtime_environment,
    weekly_work,
)
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.usage_settings import validate_permissions
lazy from agent_toolkit._atk import config_repositories

CONFIG_FILENAME = "config.json"

MODEL_TYPES = ("execute", "review", "review_fast", "chores", "chores_fast", "orchestrate", "cli", "write")

"""工程ごとに直接解決するモデル候補列の種別。"""

MODEL_DEFAULTS = {
    "execute_model": "codex:sol/high,claude:opus[1m]/medium",
    "review_model": "codex:sol/medium,claude:sonnet[1m]/medium",
    "review_fast_model": "codex:luna/medium,claude:haiku/medium",
    "chores_model": "codex:sol/medium,claude:sonnet[1m]/low",
    "chores_fast_model": "codex:luna/medium,claude:haiku/low",
    "orchestrate_model": "codex:sol/high,claude:opus[1m]/medium",
    "cli_model": "claude:opus[1m]/medium,codex:sol/high",
    "write_model": "agy:gemini-4-neon/medium",
}

PRESET_MODEL_KEYS = tuple(key for key in MODEL_DEFAULTS if key != "write_model")

PRESET_ENGINE_PREFERENCE: dict[str, dict[str, str]] = {
    "codex-balanced": {
        "execute_model": "claude",
        "review_model": "codex",
        "review_fast_model": "codex",
        "chores_model": "codex",
        "chores_fast_model": "codex",
        "orchestrate_model": "codex",
        "cli_model": "claude",
    },
    "codex-near-primary": {
        "execute_model": "codex",
        "review_model": "codex",
        "review_fast_model": "codex",
        "chores_model": "codex",
        "chores_fast_model": "codex",
        "orchestrate_model": "codex",
        "cli_model": "claude",
    },
    "codex-primary": {
        "execute_model": "codex",
        "review_model": "codex",
        "review_fast_model": "codex",
        "chores_model": "codex",
        "chores_fast_model": "codex",
        "orchestrate_model": "codex",
        "cli_model": "codex",
    },
    "claude-balanced": {
        "execute_model": "claude",
        "review_model": "codex",
        "review_fast_model": "codex",
        "chores_model": "claude",
        "chores_fast_model": "claude",
        "orchestrate_model": "claude",
        "cli_model": "claude",
    },
    "claude-primary": {
        "execute_model": "claude",
        "review_model": "claude",
        "review_fast_model": "claude",
        "chores_model": "claude",
        "chores_fast_model": "claude",
        "orchestrate_model": "claude",
        "cli_model": "claude",
    },
}


def reorder_candidates_for_engine(candidates: str, preferred_engine: str) -> str:
    parts = [part.strip() for part in candidates.split(",") if part.strip()]
    prefix = f"{preferred_engine}:"
    preferred = [part for part in parts if part.startswith(prefix)]
    others = [part for part in parts if not part.startswith(prefix)]
    return ",".join([*preferred, *others])


def preset_models(preset: str, current: Mapping[str, str] | None = None) -> dict[str, str]:
    preferences = PRESET_ENGINE_PREFERENCE[preset]
    base = MODEL_DEFAULTS if current is None else current
    return {
        key: reorder_candidates_for_engine(base.get(key, MODEL_DEFAULTS[key]), engine) for key, engine in preferences.items()
    }


PRESET_MODELS: dict[str, dict[str, str]] = {preset: preset_models(preset) for preset in PRESET_ENGINE_PREFERENCE}

APPLY_PRESET_SHOW = "show"

# IDEのリモート開発拡張はLinux側の待受ポートをWindows側へ自動転送するため、Windowsでも同じ番号を
# 未指定時の値にすると、Windowsでローカル実行したatk serveの待受ポートが転送先と衝突する。
# Windowsだけ別の番号にして衝突を避ける。
SERVE_LINUX_DEFAULT_PORT = 28766

SERVE_WINDOWS_DEFAULT_PORT = 28876


def serve_default_port(platform: str | None = None) -> int:
    return SERVE_WINDOWS_DEFAULT_PORT if (platform or sys.platform) == "win32" else SERVE_LINUX_DEFAULT_PORT


SERVE_KEY_DEFAULTS = {
    "serve_host": "127.0.0.1",
    "serve_port": str(serve_default_port()),
    "serve_plans_root": "",
    "remote_hosts": "[]",
    "serve_web_push": "false",
    "serve_web_push_details": "false",
}

SERVE_PATH_KEYS = frozenset({"serve_plans_root"})

SERVE_HOSTS_KEYS = frozenset({"remote_hosts"})

CONNECTION_KINDS = ("subscription", "credits", "payg")

CONNECTION_DEFAULTS = {
    "codex_credits_provider": "",
    "codex_payg_provider": "",
}

PATH_KEYS = SERVE_PATH_KEYS
ARRAY_KEYS = SERVE_HOSTS_KEYS

PROVIDER_KEYS = frozenset({"codex_credits_provider", "codex_payg_provider"})

SHARED_SETTINGS_FILENAME = "atk-config.json"
SHARED_SETTINGS_MIGRATION_MESSAGE = "chore: migrate shared agent settings"

WEEKLY_KEY_DEFAULTS = {
    **{work.setting: str(work.default_enabled).lower() for work in weekly_work.DEFINITIONS.values()},
    "weekly_research_x_api": "false",
}

WEEKLY_FLAG_KEYS = frozenset({*(work.setting for work in weekly_work.DEFINITIONS.values()), "weekly_research_x_api"})


WI_ATTACHMENT_LIMIT_DEFAULTS = {
    "wi_attachment_file_mib": "5",
    "wi_attachment_item_mib": "20",
    "wi_attachment_total_mib": "500",
}


AUTO_RESET_KEYS = ("codex_auto_reset", "claude_auto_reset")
LEGACY_RESET_PERMISSIONS = "usage_reset_permissions"

MUTABLE_KEY_DEFAULTS = {
    **MODEL_DEFAULTS,
    "codex_fast_mode": "auto",
    **dict.fromkeys(AUTO_RESET_KEYS, "false"),
    **CONNECTION_DEFAULTS,
    "claude_credits_env": "",
    "claude_payg_env": "",
    "payg_weekly_budget_usd": "0",
    "claude_worker_quota_guard": "true",
    "claude_code_mode": "true",
    "weekly_research_x_env": "",
    "claude_usage_limit_wait": "five-hour",
    "claude_stop_bell": "false",
    "codex_usage_limit_wait": "five-hour",
    "repositories": "{}",
    "session_review_auto_start": "true",
    **WEEKLY_KEY_DEFAULTS,
    # agents_serverが同時に作業させる委譲先の上限。論理CPU数への係数（例: 2.5x）、絶対値、offを受け付ける。
    "agents_concurrency": "2.5x",
    "dotfiles_mode": "full",
    **SERVE_KEY_DEFAULTS,
    **WI_ATTACHMENT_LIMIT_DEFAULTS,
}

# 同じprivate-notesを使う端末は共有を既定とし、端末ごとに残す設定だけを理由とともに列挙する。  # pyfltr: allow-comment
HOST_SETTING_REASONS = {
    "claude_stop_bell": "端末ごとにベルの必要性が異なるため",
    "agents_concurrency": "CPU・メモリと他のプロセスの負荷に合わせる上限のため",
    "dotfiles_mode": "端末の役割に応じた導入範囲のため",
    "serve_host": "各端末の待受アドレスと到達を許す範囲のため",
    "serve_port": "端末ごとの使用状況とポート転送時の衝突を避けるため",
    "serve_plans_root": "各端末の計画の保存パスのため",
    "remote_hosts": "接続元ごとにSSHの別名の対応先と許す接続が異なるため",
    "weekly_meta_auto_start": "同じキューに対して定時起動する1台を選ぶため",
    "weekly_architecture_auto_start": "設計点検を実行する端末とその費用を選ぶため",
    "weekly_ui_sweep_auto_start": "画面の起動・検証環境を持つ端末を選ぶため",
    "weekly_research_auto_start": "週次調査の実行を認めた端末を選ぶため",
    "weekly_research_x_api": "有償取得の承認が実行端末の認証と支出上限に結び付くため",
}

SPLIT_SETTING_KEYS = frozenset({"repositories"})

"""共有属性と端末側のパス・巡回設定へ分けて保存するキー。  pyfltr: allow-comment"""

SHARED_SETTING_KEYS = frozenset(MUTABLE_KEY_DEFAULTS) - HOST_SETTING_REASONS.keys() - SPLIT_SETTING_KEYS

SHARED_FILE_KEYS = SHARED_SETTING_KEYS | SPLIT_SETTING_KEYS | {LEGACY_RESET_PERMISSIONS}

CLAUDE_ENV_FILENAMES = {"credits": "claude-credits.env", "payg": "claude-payg.env"}
X_ENV_FILENAME = "x-api.env"
X_MAX_POSTS = 100
X_MAX_USERS = 20

STAGE_MODEL_PATTERN = re.compile(r"^(?:claude|codex|agy):[^/:,，\s]+(?:/[^/:,，\s]+)?$")

OPENCODE_MODEL_PATTERN = re.compile(r"^[^/:,@\s]+/[^/,@\s]+(?:/[^/,@\s]+)*(?:@[^/,@\s]+)?$")

CONFIG_ENV_PREFIX = "AGENT_TOOLKIT_CONFIG_"


KNOWN_MODELS = {
    "claude": frozenset({"haiku", "sonnet", "opus", "fable", "sonnet[1m]", "opus[1m]", "claude-opus-5-5"}),
    "codex": frozenset(
        {"gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-6-astra", "gpt-6-sol", "gpt-6-luna", *codex_models.FAMILIES}
    ),
    # Antigravity CLIの`--model`は、`agy models`が返す推論の深さ込みの完全スラッグと、
    # 深さを除いたベース名の双方を受理する。本ツールは深さを`--effort`で別に渡すためベース名を置く。
    # 実物を確認した日付と再検証手段は`docs/development/audit-records.md`の
    # 「agent-toolkit/agent_toolkit/_atk/config.py：Antigravity CLIのモデル指定：2026年9月18日」が持つ。
    "agy": frozenset(
        {"gemini-4-argon", "gemini-4-neon", "gemini-3.8-flash", "claude-opus-5-5", "claude-sonnet-5-5", "gpt-oss-120b"}
    ),
}

KNOWN_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


def config_dir() -> pathlib.Path:
    """platformdirsの設定ディレクトリ解決規約に従い、設定ファイル配置ディレクトリを返す。

    `appauthor=False`はWindowsでappnameが二重階層になる挙動を防ぐ。
    """
    caller = runtime_environment.current()
    if caller is not None:
        env = caller.environment
        if os.name == "nt":
            base = (
                pathlib.Path(env["LOCALAPPDATA"])
                if env.get("LOCALAPPDATA")
                else runtime_environment.home() / "AppData" / "Local"
            )
        else:
            base = (
                pathlib.Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else runtime_environment.home() / ".config"
            )
        return (base if base.is_absolute() else caller.cwd / base) / "agent-toolkit"
    return pathlib.Path(platformdirs.user_config_dir("agent-toolkit", appauthor=False))


def config_file_path() -> pathlib.Path:
    return config_dir() / CONFIG_FILENAME


def process_loop_configuration_path() -> pathlib.Path:
    return config_file_path()


def _reject_unknown_keys(path: pathlib.Path, keys: set[str], allowed: frozenset[str] | set[str]) -> None:
    unknown = sorted(keys - allowed)
    if unknown:
        joined = "、".join(unknown)
        raise _next_action.ActionableError(
            f"設定ファイル{path}に受理しないキーがある: {joined}",
            next_action=f"{path}から該当キー（{joined}）を消し、必要なら`atk config set`で設定し直す",
        )


def _reject_duplicate_shared_keys(path: pathlib.Path, data: Mapping[str, Any]) -> None:
    shared_path = shared_settings_path()
    if shared_path is None:
        return
    present_shared = set(data) & SHARED_SETTING_KEYS
    if not present_shared:
        return
    if present_shared & set(env_values.SETTING_FILES):
        disallowed = SHARED_SETTING_KEYS
    else:
        from agent_toolkit._atk import git_sync  # pylint: disable=import-outside-toplevel

        disallowed = SHARED_SETTING_KEYS if git_sync.has_remote(shared_path.parent) else env_values.SETTING_FILES
    duplicated = sorted(key for key in data if key in disallowed)
    if duplicated:
        joined = "、".join(duplicated)
        raise _next_action.ActionableError(
            f"共有設定を使う環境で、端末設定{path}に共有キーが重複している: {joined}",
            next_action=f"{path}から該当キー（{joined}）を消し、必要なら`atk config set`で共有側へ設定し直す",
        )


def load_config() -> dict[str, str]:
    path = config_file_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError, OSError:
        return {}
    if not isinstance(data, dict):
        return {}
    return local_setting_strings(data)


def local_setting_strings(data: Mapping[str, Any]) -> dict[str, str]:
    settings = {key: value for key, value in data.items() if key not in AUTO_RESET_KEYS and isinstance(value, str)}
    # 旧Codex設定の文字列と、今回明示的に設定したJSONの真偽値を区別する。  # pyfltr: allow-comment
    settings.update({key: str(data[key]).lower() for key in AUTO_RESET_KEYS if isinstance(data.get(key), bool)})
    return settings


def encode_local_setting(key: str, value: str) -> str | bool:
    return value == "true" if key in AUTO_RESET_KEYS else value


def load_config_strict(*, check_shared_duplicates: bool = True) -> dict[str, Any]:
    path = config_file_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise _next_action.ActionableError(
            f"設定ファイル{path}を読めない: {error}",
            next_action=f"{path}をJSONのobjectとして読める内容へ直して再実行する",
        ) from error
    if not isinstance(data, dict):
        raise _next_action.ActionableError(
            f"設定ファイル{path}がJSONのobjectではない",
            next_action=f"{path}をJSONのobjectへ直して再実行する",
        )
    _reject_unknown_keys(path, set(data.keys()), set(MUTABLE_KEY_DEFAULTS) | {LEGACY_RESET_PERMISSIONS})
    if check_shared_duplicates:
        _reject_duplicate_shared_keys(path, data)
    return data


def shared_settings_path() -> pathlib.Path | None:
    root = private_notes.default_private_notes(runtime_environment.home())
    return root.resolve() / SHARED_SETTINGS_FILENAME if root.is_dir() else None


def load_shared_settings(path: pathlib.Path) -> dict[str, str]:
    try:
        if path.is_symlink():
            raise ValueError("シンボリックリンクは使えません")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("共有する設定キーだけをJSON objectで指定してください")
        _reject_unknown_keys(path, set(data.keys()), SHARED_FILE_KEYS)
        for key, value in data.items():
            if not isinstance(value, str):
                raise ValueError(f"{key}は文字列で指定してください")
            if key == "repositories":
                config_repositories.parse_shared(value)
            else:
                validate_mutable_setting(key, value)
    except FileNotFoundError:
        return {}
    except _next_action.ActionableError:
        raise
    except (OSError, ValueError) as error:
        raise _next_action.ActionableError(
            f"共有設定ファイル{path}を読めない: {error}",
            next_action=f"{path}の書式を確認し、正しい設定値に直して再実行する",
        ) from error
    return data


@contextlib.contextmanager
def local_config_lock(path: pathlib.Path) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        file_lock.acquire_lock(lock)
        try:
            yield
        finally:
            file_lock.release_lock(lock)


def write_config_locked(path: pathlib.Path, config: dict[str, Any]) -> None:
    atomic_write(path, json.dumps(config, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def save_config(config: dict[str, Any]) -> None:
    path = config_file_path()
    with local_config_lock(path):
        write_config_locked(path, config)


def config_env_name(key: str) -> str:
    return f"{CONFIG_ENV_PREFIX}{key.upper()}"


def config_environment_variable_names() -> tuple[str, ...]:
    return tuple(config_env_name(key) for key in MUTABLE_KEY_DEFAULTS)


def validate_stage_model_candidates(value: str) -> None:
    candidates = value.split(",")
    if not candidates or any(
        STAGE_MODEL_PATTERN.fullmatch(candidate) is None
        and not (candidate.startswith("opencode:") and OPENCODE_MODEL_PATTERN.fullmatch(candidate.removeprefix("opencode:")))
        for candidate in candidates
    ):
        raise ValueError(
            "受理可能書式: <claude|codex|agy>:<model>[/<effort>]、"
            "opencode:<provider>/<model>[@<effort>]（複数候補はASCIIカンマ区切り）"
        )


def parse_agents_concurrency(value: str) -> tuple[str, float] | None:
    text = value.strip()
    if text == "off":
        return None
    if text.endswith("x"):
        factor = float(text[:-1])
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError("係数は正の数で指定する")
        return "factor", factor
    if text.isdecimal() and int(text) >= 1:
        return "absolute", float(int(text))
    raise ValueError("受理可能書式: 論理CPU数への係数（例: 2.5x）、1以上の整数（絶対値）、off（無効化）")


SETTING_CHOICES = {
    "serve_web_push": ("true", "false"),
    "serve_web_push_details": ("true", "false"),
    "dotfiles_mode": ("full", "minimal"),
    "claude_usage_limit_wait": ("never", "five-hour", "always"),
    "claude_stop_bell": ("true", "false"),
    "claude_worker_quota_guard": ("true", "false"),
    "claude_code_mode": ("true", "false"),
    "codex_usage_limit_wait": ("never", "five-hour", "always"),
    "codex_fast_mode": ("auto", "true", "false"),
    "session_review_auto_start": ("true", "false"),
    **dict.fromkeys(sorted(WEEKLY_FLAG_KEYS), ("true", "false")),
}

_SETTING_DESCRIPTIONS = {
    "execute_model": "実装を担当するモデル候補",
    "review_model": "通常のレビューを担当するモデル候補",
    "review_fast_model": "一括置換後レビューを担当するモデル候補",
    "chores_model": "補助作業を担当するモデル候補",
    "chores_fast_model": "軽量な補助作業を担当するモデル候補",
    "orchestrate_model": "process-loop以外の統括とrun-skillを担当するモデル候補",
    "cli_model": "process-loopの統括CLIを担当するモデル候補",
    "write_model": "文書執筆を担当するモデル候補",
    "codex_fast_mode": "Codexの高速モード（autoは契約と提供期間で判定）",
    "codex_auto_reset": "共有予約で排他してCodexのリセット権を自動で使う",
    "claude_auto_reset": "Claudeのリセット権を手動で使う目安を表示する",
    "codex_credits_provider": "Codexの有限クレジット用provider ID",
    "codex_payg_provider": "Codexの従量課金用provider ID",
    "payg_weekly_budget_usd": "従量課金APIの週次上限（USD。0で禁止、unlimitedで無制限）",
    "claude_worker_quota_guard": "Claudeの週次枠が上限に達する見込みのとき新規Claude委譲起動を警告付きで抑制する",
    "claude_code_mode": "対話Claude CodeでCode Modeを有効にするか",
    "claude_usage_limit_wait": "Claudeの利用上限に達した場合に回復を待つ範囲",
    "claude_stop_bell": "Claude Codeで応答が終わり入力待ちになったときにベルを鳴らすか",
    "codex_usage_limit_wait": "Codexの利用上限に達した場合に回復を待つ範囲",
    "repositories": "処理対象リポジトリと編集可否・検証OS・系統の登録",
    "session_review_auto_start": "会話の終わりに振り返りの候補を自動で処理するか",
    **{work.setting: f"日曜14時の週枠で{work.title}を自動で起動するか" for work in weekly_work.DEFINITIONS.values()},
    "weekly_research_x_api": "外部情報の調査でX APIの有償取得を使うか",
    "agents_concurrency": "委譲先の同時実行数の上限",
    "dotfiles_mode": "dotfilesの配布範囲",
    "serve_host": "ブラウザーから接続するサーバーの待受アドレス",
    "serve_port": "ブラウザーから接続するサーバーの待受ポート",
    "serve_web_push": "WI画面を閉じていてもWeb Push通知を送る",
    "serve_web_push_details": "Web Push通知にWIのタイトルと対象リポジトリを含める",
    "remote_hosts": "設定・処理対象WI一覧・エージェント・セッションのSSH接続先",
    "serve_plans_root": "処理対象WI一覧と付属記録の表示先の上書き。既定はprivate-notesとClaudeの設定下にある新旧の保存先",
}


def setting_format(key: str) -> str:
    if key in env_values.SETTING_FILES:
        return "1行1つのKEY=VALUE。秘密値の[REDACTED]は保持、行を削除すると変数を削除"
    if key in WI_ATTACHMENT_LIMIT_DEFAULTS:
        return "正の整数（MiB）"
    if key in SETTING_CHOICES:
        return ", ".join(SETTING_CHOICES[key])
    if key in MODEL_DEFAULTS:
        standard = "<claude|codex|agy>:<model>[/<effort>]"
        opencode = "" if key in {"orchestrate_model", "cli_model"} else " または opencode:<provider>/<model>[@<effort>]"
        return f"{standard}{opencode}。候補はASCIIカンマ区切り。effortを省略するとmedium"
    if key == "payg_weekly_budget_usd":
        return "0以上の数値（USD。0で従量課金禁止）、またはunlimited"
    if key in PATH_KEYS:
        return "パス1つ、または未指定を表す空文字列"
    if key in PROVIDER_KEYS:
        return "config.tomlのprovider ID 1つ、または空文字列"
    if key in ARRAY_KEYS:
        return "SSHホスト名のJSON文字列配列"
    return {
        "repositories": "リポジトリIDと登録属性のJSONオブジェクト",
        "agents_concurrency": "上限の整数、論理CPU数への倍率（例: 2.5x）、またはoff",
        "serve_host": "空でないホスト名またはIPアドレス",
        "serve_port": "1から65535までの整数",
        "codex_auto_reset": "trueまたはfalse（既定はfalse）",
        "claude_auto_reset": "trueまたはfalse（既定はfalse）",
    }.get(key, "設定値")


def setting_description(key: str) -> str:
    if key in env_values.SETTING_FILES:
        return "全ホストで共有する接続の環境変数。KEY・TOKEN・SECRET・PASSWORDを含む変数名の値は伏せ字で表示する。"
    return _SETTING_DESCRIPTIONS.get(key, key)


def validate_mutable_setting(key: str, value: str) -> None:
    if key in env_values.SETTING_FILES:
        env_values.parse(value)
    elif key in SETTING_CHOICES:
        if value not in SETTING_CHOICES[key]:
            raise ValueError(f"受理可能値: {setting_format(key)}")
    elif key == "payg_weekly_budget_usd":
        payg_budget.parse_budget(value)
    elif key in WI_ATTACHMENT_LIMIT_DEFAULTS:
        if not value.isdecimal() or len(value) > 9 or int(value) < 1:
            raise ValueError("1から999999999までの整数（MiB）で指定する")
    elif key in PROVIDER_KEYS:
        if any(char.isspace() or char == "," for char in value):
            raise ValueError("config.tomlのprovider ID 1つ（空白とカンマを含まない）、または空文字列で指定する")
    elif key == "serve_host":
        if not value.strip():
            raise ValueError("待受ホストを空でない文字列で指定する")
    elif key == "serve_port":
        if not value.isdecimal() or not 1 <= int(value) <= 65535:
            raise ValueError("1から65535までの整数で指定する")
    elif key in SERVE_PATH_KEYS:
        if "\n" in value or "\r" in value or "\0" in value:
            raise ValueError("パス1つ、または未指定を表す空文字列で指定する")
    elif key in SERVE_HOSTS_KEYS:
        parse_remote_hosts(value)
    elif key == "repositories":
        config_repositories.parse_local(value)
    elif key == LEGACY_RESET_PERMISSIONS:
        validate_permissions(value)
    elif key in AUTO_RESET_KEYS:
        if value not in {"true", "false"}:
            raise ValueError(f"受理可能値: {setting_format(key)}")
    elif key == "agents_concurrency":
        parse_agents_concurrency(value)
    elif key in MODEL_DEFAULTS:
        validate_stage_model_candidates(value)
        if key in {"orchestrate_model", "cli_model"} and any(
            candidate.startswith("opencode:") for candidate in value.split(",")
        ):
            raise ValueError(f"受理可能書式: {key}はclaude、codex、agyの候補だけをASCIIカンマ区切りで指定する")
    else:
        validate_stage_model_candidates(value)


@dataclasses.dataclass(frozen=True)
class ConfiguredRepository:
    repo_id: str
    worktree: pathlib.Path
    common_dir: pathlib.Path
    branch: str | None = None
    default_branch: str | None = None

    @property
    def key(self) -> str:
        return target_key(self.repo_id, self.branch)

    @property
    def is_default(self) -> bool:
        return self.branch is None or self.branch == self.default_branch


def target_key(repo_id: str, branch: str | None) -> str:
    return repo_id if branch is None else f"{repo_id}@{branch}"


def resolve_configured_repositories(*, settings: dict[str, dict[str, Any]] | None = None) -> tuple[ConfiguredRepository, ...]:
    try:
        repositories = repository_settings() if settings is None else settings
        result = []
        for repo_id, item in repositories.items():
            # pathの無い共有登録は、この端末にcloneを関連付けるまで巡回しない。  # pyfltr: allow-comment
            if not item["process_loop"] or not item.get("path"):
                continue
            location = config_repositories.locate(pathlib.Path(item["path"]))
            if location is None:
                raise ValueError(f"登録先のGit作業ツリーを解決できない: {item['path']}")
            branches = config_repositories.branch_settings(item)
            if branches is None:
                result.append(ConfiguredRepository(repo_id, location.worktree, location.common_dir))
                continue
            result.extend(
                ConfiguredRepository(repo_id, location.worktree, location.common_dir, branch, branches.default_branch)
                for branch in branches.branches
            )
        return tuple(result)
    except (OSError, UnicodeError, ValueError) as error:
        raise _next_action.ActionableError(
            str(error),
            next_action="`atk config repos list`で登録を確認し、`atk config repos set REPO --path PATH`で直して再実行する",
        ) from error


def repository_settings(*, check_paths: bool = True, read_only: bool = False) -> dict[str, dict[str, Any]]:
    del read_only
    data = load_config_strict()
    explicit = runtime_environment.environment().get(config_env_name("repositories"))
    if explicit:
        return config_repositories.parse(explicit, check_paths=check_paths)
    merged = _merged_repositories(data.get("repositories", "{}"))
    if check_paths:
        for repo_id, item in merged.items():
            if item["process_loop"] and item.get("path"):
                location = config_repositories.locate(pathlib.Path(item["path"]))
                if location is None or location.repo_id != repo_id:
                    raise ValueError(f"{repo_id}のprocess-loop対象には同じrepositoryの実在するworktreeのpathが必要")
    return merged


def persistent_repository_registration(repo_id: str) -> dict[str, Any]:
    return _merged_repositories(load_config_strict().get("repositories", "{}"), require_complete=repo_id).get(repo_id, {})


def _merged_repositories(local: object, *, require_complete: str | None = None) -> dict[str, dict[str, Any]]:
    if not isinstance(local, str):
        raise ValueError("repositoriesの保存値はJSON文字列で指定する")
    path = shared_settings_path()
    shared = load_shared_settings(path).get("repositories") if path is not None else None
    local_entries = config_repositories.parse_local(local)
    merged = config_repositories.merge(config_repositories.parse_shared(shared or "{}"), local_entries)
    if require_complete is not None and require_complete in local_entries and require_complete not in merged:
        raise ValueError(f"{require_complete} の端末登録に対応する共有登録がありません")
    return merged


def repository_branch_settings(
    *, settings: dict[str, dict[str, Any]] | None = None
) -> dict[str, config_repositories.BranchSettings]:
    repositories = repository_settings(check_paths=False) if settings is None else settings
    return {
        repo_id: branch
        for repo_id, item in repositories.items()
        if (branch := config_repositories.branch_settings(item)) is not None
    }


def parse_remote_hosts(value: str) -> tuple[str, ...]:
    try:
        hosts = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError('SSH接続先名のJSON文字列配列で指定する（例: ["remote-host"]、空配列も可）') from error
    if not isinstance(hosts, list) or any(not isinstance(host, str) or not host.strip() for host in hosts):
        raise ValueError("空でないSSH接続先名のJSON文字列配列で指定する（空配列も可）")
    return tuple(hosts)


def parse_string_list(value: str) -> tuple[str, ...]:
    try:
        items = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError('空でない文字列のJSON配列で指定する（例: ["value"]、空配列も可）') from error
    if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
        raise ValueError("空でない文字列のJSON配列で指定する（空配列も可）")
    return tuple(dict.fromkeys(item.strip() for item in items))


def mutable_setting_default(key: str) -> str:
    return MUTABLE_KEY_DEFAULTS[key]


def raw_mutable_setting(
    key: str,
    *,
    fallback: str | None = None,
    local: Mapping[str, str] | None = None,
    shared: Mapping[str, str] | None = None,
) -> str:
    """変更可能な設定の検証前の値を、環境変数、保存値、初期値の順に解決して返す。未知のキーは`KeyError`を送出する。"""
    default = mutable_setting_default(key)
    explicit = runtime_environment.environment().get(config_env_name(key), "")
    if explicit and key not in AUTO_RESET_KEYS:
        return explicit
    if local is None:
        local = local_setting_strings(load_config_strict())
    if key in SPLIT_SETTING_KEYS:
        return json.dumps(_merged_repositories(local.get(key, "{}")), ensure_ascii=False)
    if key in env_values.SETTING_FILES:
        path = shared_settings_path()
        shared = shared if shared is not None else load_shared_settings(path) if path is not None else {}
        return shared.get(key, local.get(key, default))
    if key in local:
        return local[key]
    if key in SHARED_SETTING_KEYS:
        if shared is None:
            path = shared_settings_path()
            shared = load_shared_settings(path) if path is not None else {}
        return shared.get(key, default if fallback is None else fallback)
    return default if fallback is None else fallback


def normalize_setting(key: str, value: str) -> str:
    """検証済みの値を保存・表示する正規形へ揃える。"""
    if key in PATH_KEYS:
        return config_repositories.normalize_path(value)
    if key == "repositories":
        return json.dumps(config_repositories.parse_local(value), ensure_ascii=False)
    if key == "payg_weekly_budget_usd":
        return payg_budget.normalize_budget(value)
    return value
