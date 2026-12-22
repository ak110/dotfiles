from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import pathlib
import re
import sys
from collections.abc import Generator, Mapping
from typing import Any, Literal, TypedDict

from agent_toolkit._common import (
    env_values,
    file_lock,
    payg_budget,
    private_notes,
    runtime_environment,
    storage_locations,
    usage_settings,
    weekly_work,
)
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_repositories, config_secret_readers

CONFIG_FILENAME = "config.json"

MODEL_TYPES = usage_settings.MODEL_TYPES

"""工程ごとに直接解決するモデル候補列の種別。"""

MODEL_DEFAULTS = {
    "orchestrate_model": "claude:opus[1m]/medium,codex:astra/high",
    "execute_model": "codex:astra/medium,claude:opus[1m]/medium,agy:gemini-4-neon/medium,agy:claude-opus-5-5/medium",
    "review_model": "codex:astra/medium,claude:sonnet[1m]/medium,agy:gemini-4-hydrogen/medium,agy:claude-sonnet-5-5/medium",
    "review_fast_model": "codex:luna/medium,claude:haiku/medium,agy:gemini-4-hydrogen/medium,agy:claude-sonnet-5-5/low",
    "chores_model": "claude:sonnet[1m]/low,codex:astra/medium,agy:gemini-4-neon/medium,agy:claude-sonnet-5-5/low",
    "chores_fast_model": "codex:luna/medium,agy:gemini-4-hydrogen/medium,claude:haiku/low,agy:claude-sonnet-5-5/low",
    "write_model": "agy:gemini-4-neon/medium,agy:gemini-4-hydrogen/medium,claude:opus[1m]/medium,codex:astra/medium",
}

"""工程別モデルの初回候補。期間配分の移行で保存値を一度だけ読み、保存値がない工程はこの値を使う。  pyfltr: allow-comment

冷開始では、オーケストレーターはユーザーが好むClaude、choresは定型作業を軽いClaudeモデルへ回すためSonnetを先頭に置き、執筆以外の他の工程はCodexのサブスク枠を先に使う。
agyのClaude系（Antigravityのサブスクの「Claude and GPT models」の枠）は、
Claude・Codex・agyのGemini系が尽きた時にも担当を起動できるよう、オーケストレーターと執筆以外の工程の末尾に置く。
Codexの系列は現在の品質の選好（SolよりAstra）を表す初回の値で、判断が保存されれば判断の候補を使う。

キーは編集項目ではない。保存済みの値は移行の参考値として読むだけで、`atk config set`・一時指定・設定画面では変えない。
環境変数`AGENT_TOOLKIT_CONFIG_<キー名の大文字>`は、その起動に限ってユーザーが明示した候補として期間配分の判断より優先する。
"""

STAGE_MODEL_GUIDANCE = (
    "工程別モデルは通常、期間配分の判断が許可・予算の範囲で選ぶ。"
    "候補と出所は`atk config usage`で確認し、上書きは`atk serve`の設定画面か"
    "`atk config set <工程>_models <候補列>`（例: execute_models）で行う"
)


# IDEのリモート開発拡張はLinux側の待受ポートをWindows側へ自動転送するため、Windowsでも同じ番号を
# 未指定時の値にすると、Windowsでローカル実行したatk serveの待受ポートが転送先と衝突する。
# Windowsだけ別の番号にして衝突を避ける。
SERVE_LINUX_DEFAULT_PORT = 28766

SERVE_WINDOWS_DEFAULT_PORT = 28876


def serve_default_port(platform: str | None = None) -> int:
    return SERVE_WINDOWS_DEFAULT_PORT if (platform or sys.platform) == "win32" else SERVE_LINUX_DEFAULT_PORT


SERVE_KEY_DEFAULTS = {
    "serve_host": "127.0.0.1",
    "serve_encrypted_transport": "false",
    "serve_installed": "true",
    "serve_port": str(serve_default_port()),
    "remote_hosts": "[]",
}

SERVE_HOSTS_KEYS = frozenset({"remote_hosts"})

CONNECTION_KINDS = ("subscription", "credits", "payg")

CONNECTION_DEFAULTS = {
    "codex_payg_provider": "",
    "codex_credits_provider": "",
}

ARRAY_KEYS = SERVE_HOSTS_KEYS

PROVIDER_KEYS = frozenset({"codex_payg_provider", "codex_credits_provider"})

PAYG_BUDGET_KEYS = frozenset(payg_budget.budget_setting_key(engine) for engine in payg_budget.ENGINES)
PAYG_ACCOUNT_KEYS = frozenset(payg_budget.account_setting_key(engine) for engine in payg_budget.ENGINES)
# 従量課金のアカウント名ごとに週予算を持つ`account_settings`の行のengineと、対象のengine。  pyfltr: allow-comment
PAYG_ROW_ENGINES = {f"{engine}-payg": engine for engine in payg_budget.ENGINES}
_BUDGET_ENGINES = {payg_budget.budget_setting_key(engine): engine for engine in payg_budget.ENGINES}

SHARED_SETTINGS_FILENAME = "atk-config.json"
SHARED_SETTINGS_MIGRATION_MESSAGE = "chore: migrate shared agent settings"

WEEKLY_KEY_DEFAULTS = {
    **{work.setting: str(work.default_enabled).lower() for work in weekly_work.DEFINITIONS.values()},
    "weekly_research_x_api": "false",
}

WEEKLY_FLAG_KEYS = frozenset({*(work.setting for work in weekly_work.DEFINITIONS.values()), "weekly_research_x_api"})


PROCESS_LOOP_SERVICE_SETTING = "process_loop_service"
# サービスの起動を伴うため、環境変数で上書きせず保存値だけを使う。 pyfltr: allow-comment
SAVED_ONLY_KEYS = ("ops_sources", "private_terms", PROCESS_LOOP_SERVICE_SETTING, *env_values.GEMINI_KEYS)
# 廃止したキーを実装している旧版のSSH先ホストはリセット権を使うため、汎用の設定画面から書かせない。 pyfltr: allow-comment
RETIRED_RESET_KEYS = ("claude_auto_reset", "usage_reset_permissions")

MUTABLE_KEY_DEFAULTS = {
    **CONNECTION_DEFAULTS,
    "codex_payg_weekly_budget_usd": "0",
    **dict.fromkeys(env_values.GEMINI_KEYS, ""),
    "gemini_payg_weekly_budget_usd": "0",
    "gemini_payg_account": "",
    "claude_credits_env": "",
    "claude_payg_env": "",
    "claude_payg_weekly_budget_usd": "0",
    "claude_payg_account": "",
    "codex_payg_account": "",
    "codex_auto_reset": "false",
    "account_settings": "{}",
    "claude_code_mode": "true",
    "weekly_research_x_env": "",
    env_values.PROTECTED_ENV_NAMES: "",
    env_values.PROTECTED_VALUES: "",
    "repositories": "{}",
    "session_review_auto_start": "true",
    **WEEKLY_KEY_DEFAULTS,
    "glatasks_url": "",
    "glatasks_list_name": "",
    "private_terms": "[]",
    # 委譲先の同時作業上限（1.5x・絶対値・off）。根拠: docs/development/design-agents-server.md  pyfltr: allow-comment
    "agents_concurrency": "1.5x",
    "progress_report_minutes": "0",
    "ops_sources": "[]",
    "progress_report_argv": "[]",
    "dotfiles_mode": "full",
    PROCESS_LOOP_SERVICE_SETTING: "false",
    **SERVE_KEY_DEFAULTS,
    **dict.fromkeys(usage_settings.STAGE_MODEL_KEYS, ""),
}

# 同じprivate-notesを使う端末は共有を既定とし、端末ごとに残す設定だけを理由とともに列挙する。  # pyfltr: allow-comment
HOST_SETTING_REASONS = {
    "ops_sources": "読み取れるサービスと操作の認可がホストごとに異なるため",
    **dict.fromkeys(PAYG_BUDGET_KEYS, "アカウント名の無い端末の値を、別のアカウントの端末へ及ぼさないため"),
    "gemini_payg_account": "端末ごとに従量課金の請求先が異なるため",
    "agents_concurrency": "CPU・メモリと他のプロセスの負荷に合わせる上限のため",
    "progress_report_minutes": "送信を担う端末ごとに間隔を設定するため",
    "progress_report_argv": "送信操作とその認可が端末に依存するため",
    "dotfiles_mode": "端末の役割に応じた導入範囲のため",
    PROCESS_LOOP_SERVICE_SETTING: "process-loopを常駐させる端末を1台に選ぶため",
    "serve_host": "各端末の待受アドレスと到達を許す範囲のため",
    "serve_encrypted_transport": "画面を開くURLが安全な文脈（HTTPSかlocalhost）かが端末ごとに異なるため",
    "serve_installed": "サービスの導入有無が端末ごとに異なるため",
    "serve_port": "端末ごとの使用状況とポート転送時の衝突を避けるため",
    "remote_hosts": "接続元ごとにSSHの別名の対応先と許す接続が異なるため",
    "weekly_meta_auto_start": "同じキューに対して定時起動する1台を選ぶため",
    "weekly_architecture_auto_start": "設計点検を実行する端末とその費用を選ぶため",
    "weekly_ablation_auto_start": "試行のコストを払う端末を1台に選ぶため",
    "weekly_research_auto_start": "週次調査の実行を認めた端末を選ぶため",
    "weekly_research_x_api": "有償取得の承認が実行端末の認証と支出上限に結び付くため",
    **dict.fromkeys(env_values.GEMINI_KEYS, "環境の請求先を混ぜず、資格情報を共有しないため"),
    "claude_credits_env": "端末ごとにログインするアカウントと契約が異なり、資格情報を共有のリポジトリへ複製しないため",
    "claude_payg_env": "端末ごとにログインするアカウントと契約が異なり、資格情報を共有のリポジトリへ複製しないため",
    "weekly_research_x_env": "資格情報を共有のリポジトリへ複製しないため",
    env_values.PROTECTED_VALUES: "秘匿値を共有のリポジトリへ複製しないため",
    "codex_payg_provider": "端末ごとにCodexのconfig.tomlと使う契約が異なるため",
    "codex_credits_provider": "端末ごとの専用providerとAPIクレジット契約に結び付くため",
    "claude_payg_account": "端末ごとに従量課金で使うアカウントが異なるため",
    "codex_payg_account": "端末ごとに従量課金で使うアカウントが異なるため",
}

# アカウントごとに値を持つ設定キー。値は共有設定の`account_settings`の行だけに置き、端末の値を持たない。  pyfltr: allow-comment
ACCOUNT_SETTING_KEYS = {"codex": ("codex_auto_reset",)}
RETIRED_PERMISSIONS = frozenset(
    f"{engine}_{kind}_permitted" for engine in ("claude", "codex") for kind in ("subscription", "credits")
)
PERMISSION_GUIDANCE = "サブスクリプションはログイン、クレジットは専用の接続の設定で利用を決める"
ACCOUNT_SETTING_ENGINE = {key: engine for engine, keys in ACCOUNT_SETTING_KEYS.items() for key in keys}

SPLIT_SETTING_KEYS = frozenset({"repositories"})

"""共有属性と端末側のパス・巡回設定へ分けて保存するキー。  pyfltr: allow-comment"""

# 工程別モデルの保存値は移行の参考値として共有設定から読むため、編集項目から外しても共有のキーに残す。  pyfltr: allow-comment
SHARED_SETTING_KEYS = (frozenset(MUTABLE_KEY_DEFAULTS) - HOST_SETTING_REASONS.keys() - SPLIT_SETTING_KEYS) | frozenset(
    MODEL_DEFAULTS
)

SHARED_FILE_KEYS = SHARED_SETTING_KEYS | SPLIT_SETTING_KEYS

CLAUDE_ENV_FILENAMES = {"credits": "claude-credits.env", "payg": "claude-payg.env"}
X_MAX_POSTS = 100
X_MAX_USERS = 20

STAGE_MODEL_PATTERN = re.compile(r"^(?:claude|codex|agy):[^/:,，\s]+(?:/[^/:,，\s]+)?$")

OPENCODE_MODEL_PATTERN = re.compile(r"^[^/:,@\s]+/[^/,@\s]+(?:/[^/,@\s]+)*(?:@[^/,@\s]+)?$")

CONFIG_ENV_PREFIX = "AGENT_TOOLKIT_CONFIG_"


def config_dir() -> pathlib.Path:
    return storage_locations.config_dir()


def config_file_path() -> pathlib.Path:
    return config_dir() / CONFIG_FILENAME


def process_loop_configuration_path() -> pathlib.Path:
    return config_file_path()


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
    return local_setting_strings(_revealed_secrets(data))


def local_setting_strings(data: Mapping[str, Any]) -> dict[str, str]:
    return {key: value for key, value in data.items() if isinstance(value, str)}


def load_config_strict() -> dict[str, Any]:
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
            Check.MISTAKE.explain(f"設定ファイル{path}がJSONのobjectではない"),
            next_action=f"{path}をJSONのobjectへ直して再実行する",
        )
    try:
        return _revealed_secrets(data)
    except ValueError as error:
        raise _next_action.ActionableError(
            f"設定ファイル{path}の資格情報を読めない: {error}",
            next_action="atk config setで該当する資格情報の設定を入れ直す",
        ) from error


_SECRET_SETTINGS = frozenset(env_values.SECRET_LINE_KEYS) | frozenset(env_values.GEMINI_KEYS)


def _revealed_secrets(data: dict[str, Any]) -> dict[str, Any]:
    return {
        key: env_values.reveal(value) if key in _SECRET_SETTINGS and isinstance(value, str) else value
        for key, value in data.items()
    }


def _plaintext_secret_keys(config: Mapping[str, Any]) -> list[str]:
    return [
        key
        for key in _SECRET_SETTINGS
        if isinstance(value := config.get(key), str) and value and not value.startswith(env_values.OBFUSCATED_PREFIX)
    ]


def shared_settings_path(*, fetch_if_stale: bool = False) -> pathlib.Path | None:
    """共有設定のパスを返す。  pyfltr: allow-comment

    `fetch_if_stale`は値を読むだけの入口が指定し、`atk wi`を使わないホストでも他ホストの変更が届くよう、
    最終取得が古ければ裏の取得を予約する。同期で送信する書込の入口は、予約したworkerの送信と衝突するため指定しない。
    """
    root = private_notes.default_private_notes(storage_locations.home())
    if not root.is_dir():
        return None
    if fetch_if_stale:
        # background_syncは同期を経て本モジュールの定数を読み返すため、遅延importを無効にした実行でも  # pyfltr: allow-comment
        # 循環しないよう、定数の定義を終えた後の呼び出し時に読む。  # pyfltr: allow-comment
        from agent_toolkit._atk.wi import background_sync  # noqa: PLC0415  # pylint: disable=import-outside-toplevel,cyclic-import

        background_sync.schedule_if_stale(root)
    return root.resolve() / SHARED_SETTINGS_FILENAME


def shared_storage_path() -> pathlib.Path | None:
    """共有する値の保存先を返す。  pyfltr: allow-comment

    private-notesがないかGitの作業ツリーでない端末は共有先がないため`None`を返す。
    """
    path = shared_settings_path()
    return path if path is not None and (path.parent / ".git").exists() else None


def load_shared_settings(path: pathlib.Path) -> dict[str, str]:
    try:
        if path.is_symlink():
            raise ValueError(Check.DATA.explain("シンボリックリンクは使えません"))
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(Check.MISTAKE.explain("共有する設定キーだけをJSON objectで指定してください"))
        data = {key: value for key, value in data.items() if key in SHARED_FILE_KEYS}
        # 工程別モデルの保存値は編集できないため、読めない値で共有設定を止めず参考から外す。  pyfltr: allow-comment
        for key in MODEL_DEFAULTS.keys() & data.keys():
            try:
                validate_mutable_setting(key, data[key], stored=True)
            except TypeError, ValueError:
                del data[key]
        for key, value in data.items():
            if not isinstance(value, str):
                raise ValueError(Check.MISTAKE.explain(f"{key}は文字列で指定してください"))
            if key == "repositories":
                config_repositories.parse_shared(value)
            else:
                validate_mutable_setting(key, value, stored=True)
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
    for name in env_values.GEMINI_KEYS:
        if isinstance(key := config.get(name), str):
            config = {**config, name: env_values.obfuscate(key)}
    if _plaintext_secret_keys(config) and config_secret_readers.ready():
        config = {
            key: env_values.obfuscate(value) if key in _SECRET_SETTINGS and isinstance(value, str) else value
            for key, value in config.items()
        }
    atomic_write(path, json.dumps(config, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def obfuscate_stored_secrets() -> bool:
    path = config_file_path()
    if not path.exists():
        return False
    with local_config_lock(path):
        stored = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(stored, dict) or not _plaintext_secret_keys(stored) or not config_secret_readers.ready():
            return False
        write_config_locked(path, stored)
    return True


def save_config(config: dict[str, Any]) -> None:
    path = config_file_path()
    with local_config_lock(path):
        write_config_locked(path, config)


def config_env_name(key: str) -> str:
    return f"{CONFIG_ENV_PREFIX}{key.upper()}"


def config_environment_variable_names() -> tuple[str, ...]:
    return tuple(
        config_env_name(key)
        for key in (*MUTABLE_KEY_DEFAULTS, *MODEL_DEFAULTS)
        if key not in (*env_values.GEMINI_KEYS, "ops_sources", "private_terms")
    )


def validate_stage_model_candidates(value: str) -> None:
    candidates = value.split(",")
    if not candidates or any(
        STAGE_MODEL_PATTERN.fullmatch(candidate) is None
        and not (candidate.startswith("opencode:") and OPENCODE_MODEL_PATTERN.fullmatch(candidate.removeprefix("opencode:")))
        for candidate in candidates
    ):
        raise ValueError(
            Check.MISTAKE.explain(
                "受理可能書式: <claude|codex|agy>:<model>[/<effort>]、"
                "opencode:<provider>/<model>[@<effort>]（複数候補はASCIIカンマ区切り）"
            )
        )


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


SETTING_CHOICES = {
    "serve_encrypted_transport": ("true", "false"),
    "serve_installed": ("true", "false"),
    "dotfiles_mode": ("full", "minimal"),
    PROCESS_LOOP_SERVICE_SETTING: ("true", "false"),
    "codex_auto_reset": ("true", "false"),
    "claude_code_mode": ("true", "false"),
    "session_review_auto_start": ("true", "false"),
    **dict.fromkeys(sorted(WEEKLY_FLAG_KEYS), ("true", "false")),
}

_SETTING_DESCRIPTIONS = {
    "ops_sources": "ログの観測元。読み取り専用のコマンドだけを登録し、引数や出力に秘匿値を含めない",
    "gemini_credits_api_key": env_values.GEMINI_NOTICE,
    "gemini_payg_api_key": "agyの従量課金用キー",
    "gemini_payg_weekly_budget_usd": "Geminiの従量課金APIの週次上限（USD）",
    "gemini_payg_account": "同じ請求先の端末で同じ名前にすると、週次上限を1つの値で共有し、合計使用額をその上限と比べます。",
    "execute_model": "実装を担当するモデル候補",
    "review_model": "通常のレビューを担当するモデル候補",
    "review_fast_model": "一括置換後レビューを担当するモデル候補",
    "chores_model": "補助作業を担当するモデル候補",
    "chores_fast_model": "軽量な補助作業を担当するモデル候補",
    "orchestrate_model": "オーケストレーターとrun-skillを担当するモデル候補",
    "write_model": "文書執筆を担当するモデル候補",
    "codex_payg_provider": "Codexの従量課金用provider ID",
    "codex_credits_provider": "Codexの委譲先と--creditsで使うAPIクレジット用provider ID",
    "claude_payg_weekly_budget_usd": "Claudeの従量課金APIの週次上限（USD）",
    "codex_payg_weekly_budget_usd": "Codexの従量課金APIの週次上限（USD）",
    "claude_payg_account": (
        "Claudeの従量課金のアカウント名。remote_hostsの端末と同じ名前にすると、週次上限を1つの値で共有し、使用額の合計で判定する"
    ),
    "codex_payg_account": (
        "Codexの従量課金のアカウント名。remote_hostsの端末と同じ名前にすると、週次上限を1つの値で共有し、使用額の合計で判定する"
    ),
    "codex_auto_reset": (
        "Codexの週次の利用上限に届いた時に、リセット権を1回使って委譲を続けるか（trueの間は週の利用枠の取り置きで止めない）"
    ),
    "account_settings": "アカウントごとの設定の表（Codexの自動リセットと従量課金の週次上限）",
    "claude_code_mode": "対話Claude CodeでCode Modeを有効にするか",
    "repositories": "処理対象リポジトリと編集可否・検証OS・系統の登録",
    "session_review_auto_start": "セッションの終わりに振り返りの候補を自動で処理するか",
    **{
        work.setting: f"Claudeの週間上限のリセットから12時間後に{work.title}を自動で起動するか"
        for work in weekly_work.DEFINITIONS.values()
    },
    "weekly_research_x_api": "外部情報の調査でX APIの有償取得を使うか",
    env_values.PROTECTED_ENV_NAMES: (
        "セッションに入る前に値を伏せる環境変数。名前にKEY・TOKEN・SECRET・PASSWORDを含む環境変数は、登録しなくても伏せる。"
        "値が普通の語・数値・パスの時は、変数名をそのまま書いた場合だけ伏せる"
    ),
    env_values.PROTECTED_VALUES: (
        "セッションに入る前に伏せる値。この端末だけに保存し、セッションでは[伏せた秘匿値: 名前]と表示する。"
        "保存済みの値は[REDACTED]と表示し、[REDACTED]のまま保存すると元の値を保つ"
    ),
    "glatasks_url": "タスクを取り込むGLATasksのベースURL（空欄で無効）",
    "glatasks_list_name": "GLATasksから取り込み、方針をUWIで確かめる対象のリスト名",
    "private_terms": "公開先への送信前と投稿後に照合する非公開の語",
    "agents_concurrency": "委譲先の同時実行数の上限",
    "progress_report_minutes": "WI処理中の進捗報告の間隔（分。0で無効）",
    "progress_report_argv": "WI処理中の進捗報告に使う端末の送信操作（本文を最後の引数で渡す）",
    "dotfiles_mode": "dotfilesの配布範囲",
    PROCESS_LOOP_SERVICE_SETTING: (
        "process-loopをsystemdのユーザーサービスとして常駐させるか（Linuxのみ）。"
        "有効にすると保存時に起動し、PCの再起動後も自動で起動する。端末から既に動いている時は保存できない"
    ),
    "serve_host": "ブラウザーから接続するサーバーの待受アドレス",
    "serve_encrypted_transport": (
        "ブラウザーとの通信を、HTTPSに重ねてアプリケーション層でも暗号化するか。"
        "HTTPSか127.0.0.1・localhostで開いた画面でだけ使える"
    ),
    "serve_installed": "この端末のatk serveを稼働バージョンの照合に含めるか",
    "serve_port": "ブラウザーから接続するサーバーの待受ポート",
    "remote_hosts": "設定・処理対象WI一覧・エージェント・セッションのSSH接続先",
}


def setting_format(key: str) -> str:
    if key in usage_settings.STAGE_MODEL_KEYS:
        return (
            "同じprivate-notesを使う全ホストで共有。執筆以外はclaudeとcodexを含め、<engine>:<model>[/<effort>]を"
            "試す順にカンマで区切る。空欄で期間配分の判断に任せる。一時指定はこのホストだけで、1候補でもよい"
        )
    if key in env_values.GEMINI_KEYS:
        return "空白を含まないキー1つ。空欄で削除"
    if key in env_values.SETTING_FILES:
        return "1行1つのKEY=VALUE。行を削除すると変数を削除"
    if key == env_values.PROTECTED_ENV_NAMES:
        return "1行1つの環境変数名。MYCORP_.*のように、名前の全体に合う正規表現も書ける"
    if key == env_values.PROTECTED_VALUES:
        return (
            f"1行1つの名前=値（{env_values.PROTECTED_MINIMUM_LENGTH}文字以上）。"
            "社内キー=/corp_[A-Za-z0-9]{32}/のように/で囲むと正規表現になる。行を削除すると登録を削除"
        )
    if key == "glatasks_url":
        return "http://またはhttps://で始まるURL。空欄で無効"
    if key == "glatasks_list_name":
        return "対象のリスト名。空欄で無効"
    if key == "private_terms":
        return "語を並べたJSON文字列配列。大小文字を区別せず部分一致で照合。空配列なら未照合"
    if key in SETTING_CHOICES:
        return ", ".join(SETTING_CHOICES[key])
    if key in PAYG_BUDGET_KEYS:
        return "0以上の数値（0で従量課金禁止）、またはunlimited（無制限）"
    if key in PAYG_ACCOUNT_KEYS:
        return f"{payg_budget.ACCOUNT_NAME_MAX_LENGTH}文字以内の名前（空文字列でこの端末だけの枠）"
    if key in PROVIDER_KEYS:
        return "config.tomlのprovider ID 1つ、または空文字列"
    if key in ARRAY_KEYS:
        return "SSHホスト名のJSON文字列配列"
    return {
        "ops_sources": "名前name、起票先repo、読み取り専用の引数配列argvを持つJSONオブジェクトの配列",
        "repositories": "リポジトリIDと登録属性のJSONオブジェクト",
        "agents_concurrency": "上限の整数、論理CPU数への倍率（例: 1.5x）、またはoff",
        "account_settings": "<engine>:<アカウント識別子>か<engine>-payg:<従量課金のアカウント名>をキーとする、設定キーと値の表",
        "progress_report_minutes": "0以上の整数（分）",
        "progress_report_argv": "空でない文字列を並べたJSON配列（空配列は未設定）",
        "serve_host": "空でないホスト名またはIPアドレス",
        "serve_port": "1から65535までの整数",
    }.get(key, "設定値")


def setting_description(key: str) -> str:
    if key in env_values.SETTING_FILES:
        return (
            "このホストだけで使う接続の環境変数。KEY・TOKEN・SECRET・PASSWORDを含む変数名の値は[REDACTED]と表示し、"
            "[REDACTED]のまま保存すると元の値を保つ。"
        )
    if key in usage_settings.STAGE_MODEL_KEYS:
        return _SETTING_DESCRIPTIONS[key.removesuffix("s")]
    return _SETTING_DESCRIPTIONS.get(key, key)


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


def parse_progress_report_argv(value: str) -> tuple[str, ...]:
    try:
        args = json.loads(value)
    except ValueError as error:
        raise ValueError(Check.MISTAKE.explain(setting_format("progress_report_argv"))) from error
    if not isinstance(args, list) or any(not isinstance(arg, str) or not arg.strip() or "\0" in arg for arg in args):
        raise ValueError(Check.MISTAKE.explain(setting_format("progress_report_argv")))
    return tuple(args)


def account_identifier(engine: str, raw: object) -> str | None:
    """観測したアカウントの識別子から、表の行のキーを返す。代替値や未取得の値は行のキーにしない。  pyfltr: allow-comment"""
    if not isinstance(raw, str) or not raw.strip() or raw.startswith(("unknown", "local")):
        return None
    return f"{engine}:{raw}"


def _account_row_keys(engine: str, identifier: str) -> tuple[str, ...] | None:
    """行に置けるキーを返す。行のキーとして使えない名前は`None`にする。  pyfltr: allow-comment"""
    if payg_engine := PAYG_ROW_ENGINES.get(engine):
        valid = bool(identifier) and payg_budget.parse_account(identifier) == identifier
        return (payg_budget.budget_setting_key(payg_engine),) if valid else None
    if engine not in ACCOUNT_SETTING_KEYS or account_identifier(engine, identifier) is None:
        return None
    return ACCOUNT_SETTING_KEYS[engine]


def parse_account_settings(value: str, *, keep_unknown: bool = False) -> dict[str, dict[str, str]]:
    """`account_settings`の値を検査し、行のキーごとの設定値の表として返す。  pyfltr: allow-comment

    `keep_unknown`は保存済みの表を読むときに使う。
    共有設定は版の異なる端末が読み書きするため、新しい版が足したengineの行とキーを検査せずに保ち、
    書き戻しても消さない（共有設定の最上位の未知のキーを読み飛ばすのと同じ扱い）。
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
            validate_mutable_setting(key, setting)
        if row:
            parsed[account] = dict(row)
    return parsed


def payg_budget_row(key: str, *, local: Mapping[str, str]) -> str | None:
    """この端末の従量課金のアカウント名から、週予算を置く`account_settings`の行のキーを返す。  pyfltr: allow-comment

    アカウント名が空の端末と、週予算でないキーは`None`にし、端末の保存値を使わせる。
    アカウント名は一時指定できないため、環境変数と端末の保存値だけを見る。
    """
    engine = _BUDGET_ENGINES.get(key)
    if engine is None:
        return None
    account_key = payg_budget.account_setting_key(engine)
    name = payg_budget.parse_account(
        runtime_environment.environment().get(config_env_name(account_key), "") or local.get(account_key, "")
    )
    return f"{engine}-payg:{name}" if name else None


def payg_account_budget(
    key: str, *, local: Mapping[str, str], shared: Mapping[str, str] | None = None
) -> tuple[str | None, str | None]:
    """週予算を置く行のキーと、その行に保存された値を返す。  pyfltr: allow-comment"""
    row = payg_budget_row(key, local=local)
    return row, account_row(row, local=local, shared=shared).get(key) if row else None


def parse_private_terms(value: str) -> tuple[str, ...]:
    try:
        terms = json.loads(value)
    except ValueError:
        terms = None
    if not isinstance(terms, list) or not all(isinstance(term, str) and term.strip() for term in terms):
        raise ValueError(Check.MISTAKE.explain("非公開の語は空でない文字列のJSON配列で指定してください"))
    return tuple(dict.fromkeys(terms))


def saved_private_terms() -> tuple[str, ...]:
    try:
        path = shared_settings_path()
        shared = load_shared_settings(path) if path is not None else {}
        return parse_private_terms(raw_mutable_setting("private_terms", shared=shared))
    except OSError, ValueError:
        return ()


def validate_mutable_setting(key: str, value: str, *, stored: bool = False) -> None:
    """設定値を検査する。`stored`は保存済みの値を読むときに付け、版の差で増えた項目を拒否しない。  pyfltr: allow-comment"""
    if key in env_values.GEMINI_KEYS:
        if (
            value == env_values.MASK
            or value.startswith(env_values.OBFUSCATED_PREFIX)
            or any(char.isspace() or not char.isprintable() for char in value)
        ):
            raise ValueError(Check.MISTAKE.explain("Gemini APIキーは新しいキー1つ、または削除する場合は空欄を指定してください"))
    elif key in env_values.SETTING_FILES:
        env_values.parse(value)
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
                Check.MISTAKE.explain("config.tomlのprovider ID 1つ（空白とカンマを含まない）、または空文字列で指定する")
            )
    elif key == "serve_host":
        if not value.strip():
            raise ValueError(Check.MISTAKE.explain("待受ホストを空でない文字列で指定する"))
    elif key in {"serve_port", "progress_report_minutes"}:
        diagnostic = "1から65535までの整数で指定する" if key == "serve_port" else setting_format(key)
        if not value.isdecimal() or (key == "progress_report_minutes" and not value.isascii()):
            raise ValueError(Check.MISTAKE.explain(diagnostic))
        try:
            number = int(value)
        except ValueError as error:
            raise ValueError(Check.MISTAKE.explain(diagnostic)) from error
        if key == "serve_port" and not 1 <= number <= 65535:
            raise ValueError(Check.MISTAKE.explain(diagnostic))
    elif key in SERVE_HOSTS_KEYS:
        parse_remote_hosts(value)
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
    elif key == "ops_sources":
        parse_ops_sources(value)
    elif key == "private_terms":
        parse_private_terms(value)
    elif key == "progress_report_argv":
        parse_progress_report_argv(value)
    elif key in usage_settings.STAGE_MODEL_KEYS:
        if value:
            validate_mutable_setting(key.removesuffix("s"), value)
    elif key in MODEL_DEFAULTS:
        validate_stage_model_candidates(value)
        if key == "orchestrate_model" and any(candidate.startswith("opencode:") for candidate in value.split(",")):
            raise ValueError(
                Check.MISTAKE.explain(f"受理可能書式: {key}はclaude、codex、agyの候補だけをASCIIカンマ区切りで指定する")
            )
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


def resolve_configured_repositories(
    *, settings: config_repositories.Repositories | None = None
) -> tuple[ConfiguredRepository, ...]:
    try:
        repositories = repository_settings() if settings is None else settings
        result = []
        for repo_id, item in repositories.items():
            # pathのない共有登録は、この端末にcloneを関連付けるまで巡回しない。  # pyfltr: allow-comment
            if not item["process_loop"] or not item.get("path"):
                continue
            location = config_repositories.locate(pathlib.Path(item["path"]))
            if location is None:
                raise ValueError(Check.MISTAKE.explain(f"登録先のGit作業ツリーを解決できない: {item['path']}"))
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


def repository_settings(*, check_paths: bool = True, read_only: bool = False) -> config_repositories.Repositories:
    data = load_config_strict()
    explicit = runtime_environment.environment().get(config_env_name("repositories"))
    if explicit:
        return config_repositories.parse(explicit, check_paths=check_paths)
    merged = _merged_repositories(data.get("repositories", "{}"), fetch_if_stale=not read_only)
    if check_paths:
        for repo_id, item in merged.items():
            if item["process_loop"] and item.get("path"):
                location = config_repositories.locate(pathlib.Path(item["path"]))
                if location is None or location.repo_id != repo_id:
                    raise ValueError(
                        Check.MISTAKE.explain(f"{repo_id}のprocess-loop対象には同じrepositoryの実在するworktreeのpathが必要")
                    )
    return merged


def persistent_repository_registration(repo_id: str) -> config_repositories.RepositoryEntry:
    return _merged_repositories(load_config_strict().get("repositories", "{}"), require_complete=repo_id).get(repo_id, {})


def _merged_repositories(
    local: object, *, require_complete: str | None = None, fetch_if_stale: bool = True
) -> config_repositories.Repositories:
    if not isinstance(local, str):
        raise ValueError(Check.MISTAKE.explain("repositoriesの保存値はJSON文字列で指定する"))
    path = shared_settings_path(fetch_if_stale=fetch_if_stale)
    shared = load_shared_settings(path).get("repositories") if path is not None else None
    local_entries = config_repositories.parse_local(local)
    shared_entries = config_repositories.parse_shared(shared or "{}")
    short_names = {}
    if path is not None:
        for repo_id in shared_entries:
            try:
                entry = config_repositories.read_short_name(config_repositories.shared_short_name_path(path, repo_id))
            except ValueError:
                continue
            if name := entry.get("name"):
                short_names[repo_id] = name
    merged = config_repositories.merge(shared_entries, local_entries, short_names)
    if require_complete is not None and require_complete in local_entries and require_complete not in merged:
        raise ValueError(Check.MISTAKE.explain(f"{require_complete} の端末登録に対応する共有登録がありません"))
    return merged


REPOSITORY_SCOPE_LABELS = {
    "shared": "共有",
    "no-origin": "この端末だけ（originが無いため共有しない）",
    "no-shared": "この端末だけ（共有先のprivate-notesが無い端末）",
    "pending": "この端末だけ（共有設定へ移す前の登録）",
}


def repository_scopes() -> dict[str, str]:
    """登録ごとに、共通属性の保存先（`REPOSITORY_SCOPE_LABELS`のキー）を返す。  pyfltr: allow-comment"""
    local = load_config_strict().get("repositories", "{}")
    path = shared_storage_path()
    shared = config_repositories.parse_shared(
        (load_shared_settings(path).get("repositories") if path is not None else None) or "{}"
    )
    scopes = {}
    for repo_id in config_repositories.merge(
        shared, config_repositories.parse_local(local if isinstance(local, str) else "{}")
    ):
        if repo_id in shared:
            scopes[repo_id] = "shared"
        elif not config_repositories.is_shared_id(repo_id):
            scopes[repo_id] = "no-origin"
        else:
            scopes[repo_id] = "no-shared" if path is None else "pending"
    return scopes


def repository_branch_settings(
    *, settings: config_repositories.Repositories | None = None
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
    except ValueError as error:
        raise ValueError(
            Check.MISTAKE.explain('SSH接続先名のJSON文字列配列で指定する（例: ["remote-host"]、空配列も可）')
        ) from error
    if not isinstance(hosts, list) or any(not isinstance(host, str) or not host.strip() for host in hosts):
        raise ValueError(Check.MISTAKE.explain("空でないSSH接続先名のJSON文字列配列で指定する（空配列も可）"))
    return tuple(hosts)


def parse_string_list(value: str) -> tuple[str, ...]:
    try:
        items = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError(Check.MISTAKE.explain('空でない文字列のJSON配列で指定する（例: ["value"]、空配列も可）')) from error
    if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
        raise ValueError(Check.MISTAKE.explain("空でない文字列のJSON配列で指定する（空配列も可）"))
    return tuple(dict.fromkeys(item.strip() for item in items))


def mutable_setting_default(key: str) -> str:
    return MUTABLE_KEY_DEFAULTS[key]


def raw_mutable_setting(
    key: str,
    *,
    fallback: str | None = None,
    local: Mapping[str, str] | None = None,
    shared: Mapping[str, str] | None = None,
    account: str | None = None,
) -> str:
    """変更可能な設定の検証前の値を、環境変数、アカウントの行、保存値、初期値の順に解決して返す。  pyfltr: allow-comment

    未知のキーは`KeyError`を送出する。

    `account`は`account_identifier`の形の行のキーで、アカウントごとに値を持てるキーだけが表を引く。
    アカウントごとに値を持てるキーはホストの保存値を読まず、行に値がなければ初期値を返す。
    従量課金の週予算は、アカウント名のある端末ではその名前の行を端末の保存値より先に使う。
    """
    default = mutable_setting_default(key)
    explicit = runtime_environment.environment().get(config_env_name(key), "")
    if explicit and key not in SAVED_ONLY_KEYS:
        return explicit
    if key in ACCOUNT_SETTING_ENGINE:
        row = account_row(account, local=local, shared=shared) if account is not None else {}
        return row.get(key, default if fallback is None else fallback)
    if local is None:
        local = local_setting_strings(load_config_strict())
    if key in SPLIT_SETTING_KEYS:
        return json.dumps(_merged_repositories(local.get(key, "{}")), ensure_ascii=False)
    if key in PAYG_BUDGET_KEYS and (budget := payg_account_budget(key, local=local, shared=shared)[1]) is not None:
        return budget
    if key in SHARED_SETTING_KEYS:
        # 端末側に残る共有キーは共有設定へ移すまでの値で、共有に値があれば共有の値で動く。  pyfltr: allow-comment
        if shared is None:
            path = shared_settings_path(fetch_if_stale=True)
            shared = load_shared_settings(path) if path is not None else {}
        if key in shared:
            return shared[key]
    if key in local:
        return local[key]
    return default if fallback is None else fallback


def account_row(
    account: str, *, local: Mapping[str, str] | None = None, shared: Mapping[str, str] | None = None
) -> dict[str, str]:
    """共有設定の`account_settings`から、アカウントの行を返す。行がなければ空にする。  pyfltr: allow-comment"""
    table = raw_mutable_setting("account_settings", local=local, shared=shared)
    return parse_account_settings(table, keep_unknown=True).get(account, {})


def normalize_setting(key: str, value: str) -> str:
    """検証済みの値を保存・表示する正規形へ揃える。"""
    if key == "repositories":
        return json.dumps(config_repositories.parse_local(value), ensure_ascii=False)
    if key in PAYG_BUDGET_KEYS:
        return payg_budget.normalize_budget(value)
    if key in PAYG_ACCOUNT_KEYS:
        return payg_budget.parse_account(value)
    if key == "account_settings":
        return json.dumps(parse_account_settings(value, keep_unknown=True), ensure_ascii=False, sort_keys=True)
    return value
