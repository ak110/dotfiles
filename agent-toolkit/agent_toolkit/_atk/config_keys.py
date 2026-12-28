from __future__ import annotations

import dataclasses
import datetime
import re
import sys

from agent_toolkit._common import env_values, payg_budget, usage_settings, weekly_work

MODEL_TYPES = usage_settings.MODEL_TYPES

MODEL_DEFAULTS = {
    "orchestrate_model": "claude:opus[1m]/medium,codex:astra/high",
    "execute_model": (
        "codex:astra/medium,claude:opus[1m]/medium,agy:gemini-4-neon/medium,claude:sonnet[1m]/medium,agy:claude-opus-5-5/medium"
    ),
    "review_model": "codex:astra/medium,claude:sonnet[1m]/medium,agy:gemini-helium/medium,agy:claude-sonnet-5-5/medium",
    "review_fast_model": "codex:luna/medium,claude:haiku/medium,agy:gemini-helium/medium,agy:claude-sonnet-5-5/low",
    "chores_model": (
        "claude:sonnet[1m]/low,codex:astra/medium,agy:gemini-4-neon/medium,agy:gemini-helium/medium,agy:claude-sonnet-5-5/low"
    ),
    "chores_fast_model": "codex:luna/medium,agy:gemini-helium/medium,claude:haiku/low,agy:claude-sonnet-5-5/low",
    "write_model": "agy:gemini-4-neon/medium,agy:gemini-helium/medium,claude:opus[1m]/medium,codex:astra/medium",
}

STAGE_MODEL_GUIDANCE = (
    "工程別モデルは通常、期間配分の判断が許可・予算の範囲で選ぶ。"
    "候補と出所は`atk config usage`で確認し、上書きは`atk serve`の設定画面か"
    "`atk config set <工程>_models <候補列>`（例: execute_models）で行う"
)

# IDEのリモート開発拡張はLinux側の待受ポートをWindows側へ自動転送するため、Windowsでも同じ番号を未指定時の値にすると、
# Windowsでローカル実行したatk serveの待受ポートが転送先と衝突する。 pyfltr: allow-comment(外部制約)
SERVE_LINUX_DEFAULT_PORT = 28766

SERVE_WINDOWS_DEFAULT_PORT = 28876


def serve_default_port(platform: str | None = None) -> int:
    return SERVE_WINDOWS_DEFAULT_PORT if (platform or sys.platform) == "win32" else SERVE_LINUX_DEFAULT_PORT


SERVE_SERVICE_SETTING = "serve_service"

SERVE_HOSTS_KEYS = frozenset({"remote_hosts"})

CONNECTION_KINDS = ("subscription", "credits", "payg")

ARRAY_KEYS = SERVE_HOSTS_KEYS

PROVIDER_KEYS = frozenset({"codex_payg_provider", "codex_credits_provider"})

PAYG_BUDGET_KEYS = frozenset(payg_budget.budget_setting_key(engine) for engine in payg_budget.ENGINES)

PAYG_ACCOUNT_KEYS = frozenset(payg_budget.account_setting_key(engine) for engine in payg_budget.ENGINES)

PAYG_ROW_ENGINES = {f"{engine}-payg": engine for engine in payg_budget.ENGINES}

BUDGET_ENGINES = {payg_budget.budget_setting_key(engine): engine for engine in payg_budget.ENGINES}

WEEKLY_KEY_DEFAULTS = {}
for work in weekly_work.DEFINITIONS.values():
    WEEKLY_KEY_DEFAULTS[work.setting] = str(work.default_enabled).lower()
    if work.setting == "weekly_research_auto_start":
        WEEKLY_KEY_DEFAULTS["weekly_research_x_api"] = "false"

WEEKLY_FLAG_KEYS = frozenset(WEEKLY_KEY_DEFAULTS)


@dataclasses.dataclass(frozen=True)
class SharedCopy:
    keys: frozenset[str]
    registered: datetime.date


# 端末ごとの設定だった旧バージョンの端末は、共有設定を保存する時にこのキーを消す。
# 公開担当の端末が控えを持ち、消えたら共有設定へ戻す。
# 既定値と同じ値も書き、「消された」と「既定値を選んだ」を区別する。
# pyfltr: allow-comment(判断の理由)
SHARED_COPY = SharedCopy(WEEKLY_FLAG_KEYS, datetime.date(2026, 12, 25))

PROCESS_LOOP_SERVICE_SETTING = "process_loop_service"

SAVED_ONLY_KEYS = ("ops_sources", "private_terms", PROCESS_LOOP_SERVICE_SETTING, "serve_auth", *env_values.GEMINI_KEYS)

# 廃止したキーを実装している旧バージョンのSSH先ホストはリセット権を使うため、汎用の設定画面から書かせない。
# pyfltr: allow-comment(判断の理由)
RETIRED_RESET_KEYS = ("claude_auto_reset", "usage_reset_permissions")

SETTING_GROUPS = {
    "connections": {
        "claude_credits_env": "",
        "claude_payg_env": "",
        "claude_payg_weekly_budget_usd": "0",
        "claude_payg_account": "",
        "claude_code_mode": "true",
        "codex_credits_provider": "",
        "codex_payg_provider": "",
        "codex_payg_weekly_budget_usd": "0",
        "codex_payg_account": "",
        "codex_auto_reset": "false",
        **dict.fromkeys(env_values.GEMINI_KEYS, ""),
        "gemini_payg_weekly_budget_usd": "0",
        "gemini_payg_account": "",
        "account_settings": "{}",
    },
    "models": dict.fromkeys(usage_settings.STAGE_MODEL_KEYS, ""),
    "repos": {"repositories": "{}"},
    "integrations": {
        "glatasks_url": "",
        "glatasks_list_name": "",
        "entra_tenant_id": "",
        "entra_client_id": "",
        "entra_certificate_file": "",
        "x_api_env": "",
    },
    "automation": {
        PROCESS_LOOP_SERVICE_SETTING: "false",
        "session_review_auto_start": "true",
        **WEEKLY_KEY_DEFAULTS,
        "ops_sources": "[]",
    },
    "secrets": {env_values.PROTECTED_ENV_NAMES: "", env_values.PROTECTED_VALUES: "", "private_terms": "[]"},
    "serve": {
        "serve_host": "127.0.0.1",
        "serve_port": str(serve_default_port()),
        SERVE_SERVICE_SETTING: "auto",
        "remote_hosts": "[]",
        "serve_auth": "false",
        "serve_encrypted_transport": "false",
    },
    "other": {"agents_concurrency": "1.5x", "dotfiles_mode": "full"},
}

MUTABLE_KEY_DEFAULTS = {key: value for settings in SETTING_GROUPS.values() for key, value in settings.items()}
SETTING_GROUP = {key: group for group, settings in SETTING_GROUPS.items() for key in settings}

HOST_SETTING_REASONS = {
    "ops_sources": "読み取れるサービスと操作の認可がホストごとに異なるため",
    **dict.fromkeys(PAYG_BUDGET_KEYS, "アカウント名の無い端末の値を、別のアカウントの端末へ及ぼさないため"),
    "gemini_payg_account": "端末ごとに従量課金の請求先が異なるため",
    "entra_certificate_file": "秘密鍵を置く端末と場所が端末ごとに異なるため",
    "agents_concurrency": "CPU・メモリと他のプロセスの負荷に合わせる上限のため",
    "dotfiles_mode": "端末の役割に応じた導入範囲のため",
    PROCESS_LOOP_SERVICE_SETTING: "process-loopを常駐させる端末を1台に選ぶため",
    "serve_host": "各端末の待受アドレスと到達を許す範囲のため",
    "serve_encrypted_transport": "画面を開くURLが安全な文脈（HTTPSかlocalhost）かが端末ごとに異なるため",
    "serve_auth": "パスキーの登録と、他の人も使う環境かが端末ごとに異なるため",
    SERVE_SERVICE_SETTING: "atk serveを常駐させるかが端末ごとに異なるため",
    "serve_port": "端末ごとの使用状況とポート転送時の衝突を避けるため",
    "remote_hosts": "接続元ごとにSSHの別名の対応先と許す接続が異なるため",
    **dict.fromkeys(env_values.GEMINI_KEYS, "環境の請求先を混ぜず、資格情報を共有しないため"),
    "claude_credits_env": "端末ごとにログインするアカウントと契約が異なり、資格情報を共有のリポジトリへ複製しないため",
    "claude_payg_env": "端末ごとにログインするアカウントと契約が異なり、資格情報を共有のリポジトリへ複製しないため",
    "x_api_env": "資格情報を共有のリポジトリへ複製しないため",
    env_values.PROTECTED_VALUES: "秘匿値を共有のリポジトリへ複製しないため",
    "codex_payg_provider": "端末ごとにCodexのconfig.tomlと使う契約が異なるため",
    "codex_credits_provider": "端末ごとの専用プロバイダーとAPIクレジット契約に結び付くため",
    "claude_payg_account": "端末ごとに従量課金で使うアカウントが異なるため",
    "codex_payg_account": "端末ごとに従量課金で使うアカウントが異なるため",
}

ACCOUNT_SETTING_KEYS = {"codex": ("codex_auto_reset",)}

RETIRED_PERMISSIONS = frozenset(
    f"{engine}_{kind}_permitted" for engine in ("claude", "codex") for kind in ("subscription", "credits")
)

PERMISSION_GUIDANCE = "サブスクリプションはログイン、クレジットは専用の接続の設定で利用を決める"

ACCOUNT_SETTING_ENGINE = {key: engine for engine, keys in ACCOUNT_SETTING_KEYS.items() for key in keys}

SPLIT_SETTING_KEYS = frozenset({"repositories"})

SHARED_SETTING_KEYS = (frozenset(MUTABLE_KEY_DEFAULTS) - HOST_SETTING_REASONS.keys() - SPLIT_SETTING_KEYS) | frozenset(
    MODEL_DEFAULTS
)

SHARED_FILE_KEYS = SHARED_SETTING_KEYS | SPLIT_SETTING_KEYS

CLAUDE_ENV_FILENAMES = {"credits": "claude-credits.env", "payg": "claude-payg.env"}

STAGE_MODEL_PATTERN = re.compile(r"^(?:claude|codex|agy):[^/:,，\s]+(?:/[^/:,，\s]+)?$")

OPENCODE_MODEL_PATTERN = re.compile(r"^[^/:,@\s]+/[^/,@\s]+(?:/[^/,@\s]+)*(?:@[^/,@\s]+)?$")

CONFIG_ENV_PREFIX = "AGENT_TOOLKIT_CONFIG_"


@dataclasses.dataclass(frozen=True)
class RenamedKey:
    name: str
    registered: datetime.date


RENAMED_KEYS = {
    "serve_installed": RenamedKey(SERVE_SERVICE_SETTING, datetime.date(2026, 12, 25)),
    "weekly_research_x_env": RenamedKey("x_api_env", datetime.date(2026, 12, 25)),
    "mail_tenant_id": RenamedKey("entra_tenant_id", datetime.date(2026, 12, 28)),
    "mail_client_id": RenamedKey("entra_client_id", datetime.date(2026, 12, 28)),
    "mail_certificate_file": RenamedKey("entra_certificate_file", datetime.date(2026, 12, 28)),
}

SETTING_CHOICES = {
    "serve_encrypted_transport": ("true", "false"),
    "serve_auth": ("true", "false"),
    SERVE_SERVICE_SETTING: ("auto", "true", "false"),
    "dotfiles_mode": ("full", "minimal"),
    PROCESS_LOOP_SERVICE_SETTING: ("true", "false"),
    "codex_auto_reset": ("true", "false"),
    "claude_code_mode": ("true", "false"),
    "session_review_auto_start": ("true", "false"),
    **dict.fromkeys(sorted(WEEKLY_FLAG_KEYS), ("true", "false")),
}
