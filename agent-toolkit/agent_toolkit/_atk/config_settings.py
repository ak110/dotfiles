from __future__ import annotations

import contextlib
import dataclasses
import json
import pathlib
from collections.abc import Generator, Mapping
from typing import Any

from agent_toolkit._atk.config_keys import ACCOUNT_SETTING_ENGINE as ACCOUNT_SETTING_ENGINE
from agent_toolkit._atk.config_keys import ACCOUNT_SETTING_KEYS as ACCOUNT_SETTING_KEYS
from agent_toolkit._atk.config_keys import ARRAY_KEYS as ARRAY_KEYS
from agent_toolkit._atk.config_keys import BUDGET_ENGINES
from agent_toolkit._atk.config_keys import CLAUDE_ENV_FILENAMES as CLAUDE_ENV_FILENAMES
from agent_toolkit._atk.config_keys import CONFIG_ENV_PREFIX as CONFIG_ENV_PREFIX
from agent_toolkit._atk.config_keys import HOST_SETTING_REASONS as HOST_SETTING_REASONS
from agent_toolkit._atk.config_keys import MODEL_DEFAULTS as MODEL_DEFAULTS
from agent_toolkit._atk.config_keys import MODEL_TYPES as MODEL_TYPES
from agent_toolkit._atk.config_keys import MUTABLE_KEY_DEFAULTS as MUTABLE_KEY_DEFAULTS
from agent_toolkit._atk.config_keys import PAYG_ACCOUNT_KEYS as PAYG_ACCOUNT_KEYS
from agent_toolkit._atk.config_keys import PAYG_BUDGET_KEYS as PAYG_BUDGET_KEYS
from agent_toolkit._atk.config_keys import PERMISSION_GUIDANCE as PERMISSION_GUIDANCE
from agent_toolkit._atk.config_keys import PROCESS_LOOP_SERVICE_SETTING as PROCESS_LOOP_SERVICE_SETTING
from agent_toolkit._atk.config_keys import PROVIDER_KEYS as PROVIDER_KEYS
from agent_toolkit._atk.config_keys import RENAMED_KEYS as RENAMED_KEYS
from agent_toolkit._atk.config_keys import RETIRED_PERMISSIONS as RETIRED_PERMISSIONS
from agent_toolkit._atk.config_keys import RETIRED_RESET_KEYS as RETIRED_RESET_KEYS
from agent_toolkit._atk.config_keys import SAVED_ONLY_KEYS as SAVED_ONLY_KEYS
from agent_toolkit._atk.config_keys import SERVE_HOSTS_KEYS as SERVE_HOSTS_KEYS
from agent_toolkit._atk.config_keys import SERVE_SERVICE_SETTING as SERVE_SERVICE_SETTING
from agent_toolkit._atk.config_keys import SETTING_CHOICES as SETTING_CHOICES
from agent_toolkit._atk.config_keys import SHARED_COPY as SHARED_COPY
from agent_toolkit._atk.config_keys import SHARED_FILE_KEYS as SHARED_FILE_KEYS
from agent_toolkit._atk.config_keys import SHARED_SETTING_KEYS as SHARED_SETTING_KEYS
from agent_toolkit._atk.config_keys import SPLIT_SETTING_KEYS as SPLIT_SETTING_KEYS
from agent_toolkit._atk.config_keys import STAGE_MODEL_GUIDANCE as STAGE_MODEL_GUIDANCE
from agent_toolkit._atk.config_keys import serve_default_port as serve_default_port
from agent_toolkit._atk.config_values import ConcurrencySetting as ConcurrencySetting
from agent_toolkit._atk.config_values import OpsSource as OpsSource
from agent_toolkit._atk.config_values import account_identifier as account_identifier
from agent_toolkit._atk.config_values import parse_account_settings as parse_account_settings
from agent_toolkit._atk.config_values import parse_agents_concurrency as parse_agents_concurrency
from agent_toolkit._atk.config_values import parse_ops_sources as parse_ops_sources
from agent_toolkit._atk.config_values import parse_private_terms
from agent_toolkit._atk.config_values import parse_remote_hosts as parse_remote_hosts
from agent_toolkit._atk.config_values import validate_mutable_setting as validate_mutable_setting
from agent_toolkit._atk.config_values import validate_stage_model_candidates as validate_stage_model_candidates
from agent_toolkit._common import (
    env_values,
    file_lock,
    payg_budget,
    private_notes,
    runtime_environment,
    storage_locations,
    usage_settings,
)
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_repositories, config_secret_readers

CONFIG_FILENAME = "config.json"


SHARED_SETTINGS_FILENAME = "atk-config.json"
SHARED_SETTINGS_MIGRATION_MESSAGE = "chore: migrate shared agent settings"


def config_dir() -> pathlib.Path:
    return storage_locations.config_dir()


def config_file_path() -> pathlib.Path:
    return config_dir() / CONFIG_FILENAME


def load_config() -> dict[str, str]:
    path = config_file_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return local_setting_strings(_revealed_secrets(_with_current_names(data)))
    except OSError, ValueError:
        return {}


def check_renamed(key: str) -> None:
    if (renamed := RENAMED_KEYS.get(key)) is not None:
        raise _next_action.ActionableError(
            Check.MISTAKE.explain(f"{key}は{renamed.name}へ改名した"), next_action=f"{renamed.name}を指定して再実行する"
        )


def _with_current_names(data: dict[str, Any]) -> dict[str, Any]:
    """読む時に読み替え、次の保存で新しい名前だけにする。
    同じ端末で前のバージョンがまだ動く間も、保存するまでは前の名前の値が残る。 pyfltr: allow-comment(判断の理由)
    """
    if not data.keys() & RENAMED_KEYS.keys():
        return data
    renamed = {new.name: data[old] for old, new in RENAMED_KEYS.items() if old in data}
    return renamed | {key: value for key, value in data.items() if key not in RENAMED_KEYS}


class InvalidText(str):
    pass


def editable_text(value: object) -> str:
    if isinstance(value, str):
        return value
    # 数値をそのまま文字にすると正常な予算と区別できず、同額に直しても保存できない。 pyfltr: allow-comment(判断の理由)
    return InvalidText("文字列ではありません: " + json.dumps(value, ensure_ascii=False, sort_keys=True))


def editable_local_settings(data: Mapping[str, Any]) -> dict[str, str]:
    local = local_setting_strings(data)
    for key in (PAYG_BUDGET_KEYS | PAYG_ACCOUNT_KEYS | {"account_settings"}) & data.keys():
        local[key] = editable_text(data[key])
    return local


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
            next_action=f"{path}をJSONのオブジェクトとして読める内容へ直して再実行する",
        ) from error
    if not isinstance(data, dict):
        raise _next_action.ActionableError(
            Check.MISTAKE.explain(f"設定ファイル{path}がJSONのオブジェクトではない"),
            next_action=f"{path}をJSONのオブジェクトへ直して再実行する",
        )
    try:
        return _revealed_secrets(_with_current_names(data))
    except ValueError as error:
        raise _next_action.ActionableError(
            f"設定ファイル{path}の資格情報を読めない: {error}",
            next_action=for_error(error, known="atk config setで該当する資格情報の設定を入れ直す"),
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
    """`fetch_if_stale`は値を読むだけの入口が指定し、`atk wi`を使わないホストでも他ホストの変更が届くよう、最終取得が古
    ければ裏の取得を予約する。
    同期で送信する書込の入口は、予約したワーカーの送信と衝突するため指定しない。 pyfltr: allow-comment(判断の理由)
    """
    root = private_notes.default_private_notes(storage_locations.home())
    if not root.is_dir():
        return None
    if fetch_if_stale:
        # background_syncは同期を経て本モジュールの定数を読み返すため、遅延インポートを無効にした実行でも
        # 循環しないよう、定数の定義を終えた後の呼び出し時に読む。 pyfltr: allow-comment(判断の理由)
        from agent_toolkit._atk.wi import background_sync  # noqa: PLC0415  # pylint: disable=import-outside-toplevel,cyclic-import

        background_sync.schedule_if_stale(root)
    return root.resolve() / SHARED_SETTINGS_FILENAME


def shared_storage_path() -> pathlib.Path | None:
    path = shared_settings_path()
    return path if path is not None and (path.parent / ".git").exists() else None


_EXTENSIBLE_KEYS = SETTING_CHOICES.keys() | MODEL_DEFAULTS.keys() | set(usage_settings.STAGE_MODEL_KEYS)
_HOST_ONLY_KEYS = (HOST_SETTING_REASONS.keys() - SETTING_CHOICES.keys() - {"agents_concurrency"}) | {"gemini_api_key"}


def load_shared_settings(path: pathlib.Path, *, defer_accounts: bool = False) -> dict[str, str]:
    values, _ = shared_settings_for_update(path, defer_accounts=defer_accounts)
    for key in values.keys() & _EXTENSIBLE_KEYS:
        try:
            validate_mutable_setting(key, values[key], stored=True)
        except ValueError:
            del values[key]
    return values


def shared_settings_for_update(path: pathlib.Path, *, defer_accounts: bool) -> tuple[dict[str, str], dict[str, object]]:
    values, unknown, _ = _read_shared_settings(path, defer_accounts=defer_accounts)
    return values, unknown


def _read_shared_settings(
    path: pathlib.Path, *, defer_accounts: bool
) -> tuple[dict[str, str], dict[str, object], config_repositories.Repositories]:
    repositories: config_repositories.Repositories = {}
    try:
        if path.is_symlink():
            raise ValueError(Check.DATA.explain("シンボリックリンクは使えません"))
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(Check.MISTAKE.explain("共有する設定キーだけをJSONオブジェクトで指定してください"))
        normalized = _with_current_names(data)
        unknown = {
            key: value for key, value in normalized.items() if key not in SHARED_FILE_KEYS and key not in _HOST_ONLY_KEYS
        }
        data = {key: value for key, value in normalized.items() if key in SHARED_FILE_KEYS}
        for key, value in data.items():
            if key == "account_settings" and defer_accounts:
                data[key] = editable_text(value)
                continue
            if not isinstance(value, str):
                raise ValueError(Check.MISTAKE.explain(f"{key}は文字列で指定してください"))
            if key == "repositories":
                repositories = config_repositories.parse_shared(value)
            elif key not in _EXTENSIBLE_KEYS:
                validate_mutable_setting(key, value, stored=True)
    except FileNotFoundError:
        return {}, {}, {}
    except _next_action.ActionableError:
        raise
    except (OSError, ValueError) as error:
        raise _next_action.ActionableError(
            f"共有設定ファイル{path}を読めない: {error}",
            next_action=for_error(
                error,
                known=f"{path}の、理由に示した値を直す" if isinstance(error, ValueError) else None,
                hint=f"設定の保存先は{path}",
            ),
        ) from error
    return data, unknown, repositories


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
    return tuple(config_env_name(key) for key in (*MUTABLE_KEY_DEFAULTS, *MODEL_DEFAULTS) if key not in SAVED_ONLY_KEYS)


def payg_budget_row(key: str, *, local: Mapping[str, str]) -> str | None:
    engine = BUDGET_ENGINES.get(key)
    if engine is None:
        return None
    account_key = payg_budget.account_setting_key(engine)
    if isinstance(local.get(account_key), InvalidText):
        raise ValueError(local[account_key])
    name = payg_budget.parse_account(
        runtime_environment.environment().get(config_env_name(account_key), "") or local.get(account_key, "")
    )
    return f"{engine}-payg:{name}" if name else None


def payg_account_budget(
    key: str, *, local: Mapping[str, str], shared: Mapping[str, str] | None = None
) -> tuple[str | None, str | None]:
    row = payg_budget_row(key, local=local)
    return row, account_row(row, local=local, shared=shared).get(key) if row else None


def load_private_terms() -> tuple[str, ...]:
    path = shared_settings_path()
    shared = load_shared_settings(path) if path is not None else {}
    return parse_private_terms(raw_mutable_setting("private_terms", shared=shared))


def saved_private_terms() -> tuple[str, ...]:
    try:
        return load_private_terms()
    except OSError, ValueError:
        return ()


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


def target_key(repo_id: str, branch: str | None) -> str:
    return repo_id if branch is None else f"{repo_id}@{branch}"


def resolve_configured_repositories(
    *, settings: config_repositories.Repositories | None = None
) -> tuple[ConfiguredRepository, ...]:
    try:
        repositories = repository_settings() if settings is None else settings
        result = []
        for repo_id, item in repositories.items():
            if not item["process_loop"] or not item.get("path"):
                continue
            location = config_repositories.locate(pathlib.Path(item["path"]))
            if location is None:
                raise _next_action.ActionableError(
                    Check.MISTAKE.explain(f"登録先のGit作業ツリーを解決できない: {item['path']}"),
                    next_action="リポジトリの登録のpathを、実在するGitの作業ツリーへ直す",
                )
            branches = config_repositories.branch_settings(item)
            if branches is None:
                result.append(ConfiguredRepository(repo_id, location.worktree, location.common_dir))
                continue
            result.extend(
                ConfiguredRepository(repo_id, location.worktree, location.common_dir, branch, branches.default_branch)
                for branch in branches.branches
            )
        return tuple(result)
    except _next_action.ActionableError:
        raise
    except (OSError, UnicodeError, ValueError) as error:
        raise _next_action.ActionableError(
            str(error),
            next_action=for_error(
                error, hint="登録は`atk config repos list`で確かめ、場所の誤りは`atk config repos set REPO --path PATH`で直す"
            ),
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
                    raise _next_action.ActionableError(
                        f"{repo_id}のクローンが登録したpathにない: {item['path']}",
                        next_action=(
                            f"`atk config repos set {repo_id} --path <クローンのパス>`で今の場所を登録するか、"
                            f"`atk config repos set {repo_id} --no-process-loop`でprocess-loopの対象から外す"
                        ),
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
    shared_entries = _read_shared_settings(path, defer_accounts=True)[2] if path is not None else {}
    local_entries = config_repositories.parse_local(local)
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
        raise _next_action.ActionableError(
            Check.MISTAKE.explain(f"{require_complete} の端末登録に対応する共有登録がありません"),
            next_action="このリポジトリを登録し直す",
        )
    return merged


REPOSITORY_SCOPE_LABELS = {
    "shared": "共有",
    "no-origin": "この端末だけ（originが無いため共有しない）",
    "no-shared": "この端末だけ（共有先のprivate-notesが無い端末）",
    "pending": "この端末だけ（共有設定へ移す前の登録）",
}


def repository_scopes() -> dict[str, str]:
    local = load_config_strict().get("repositories", "{}")
    path = shared_storage_path()
    shared = _read_shared_settings(path, defer_accounts=True)[2] if path is not None else {}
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
        if shared is None:
            path = shared_settings_path(fetch_if_stale=True)
            shared = load_shared_settings(path, defer_accounts=True) if path is not None else {}
        if key in shared:
            return shared[key]
    if key in local:
        return local[key]
    return default if fallback is None else fallback


def account_row(
    account: str, *, local: Mapping[str, str] | None = None, shared: Mapping[str, str] | None = None
) -> dict[str, str]:
    table = raw_mutable_setting("account_settings", local=local, shared=shared)
    row = parse_account_settings(table, keep_unknown=True).get(account, {})
    return {key: value for key, value in row.items() if key not in SETTING_CHOICES or value in SETTING_CHOICES[key]}


def normalize_setting(key: str, value: str) -> str:
    if key == "repositories":
        return json.dumps(config_repositories.parse_local(value), ensure_ascii=False)
    if key in PAYG_BUDGET_KEYS:
        return payg_budget.normalize_budget(value)
    if key in PAYG_ACCOUNT_KEYS:
        return payg_budget.parse_account(value)
    if key == "account_settings":
        return json.dumps(parse_account_settings(value, keep_unknown=True), ensure_ascii=False, sort_keys=True)
    return value


def repository_choices() -> tuple[list[str], dict[str, str]]:
    try:
        repositories = repository_settings(check_paths=False, read_only=True)
    except OSError, UnicodeError, ValueError, _next_action.ActionableError:
        return [], {}
    return sorted(repositories), {
        repo_id: short_name
        for repo_id, item in repositories.items()
        if isinstance(short_name := item.get("short_name"), str) and short_name
    }
