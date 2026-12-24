import json
import logging
import shutil
from pathlib import Path
from typing import Literal, cast

from agent_toolkit._common import dotfiles_mode

from pytools._internal import (
    claude_common,
    claude_marketplace,
    claude_plugin_references,
    claude_plugin_settings,
    codex_plugin_manifests,
    common,
    external_pstack,
    external_web_guidance,
    log_format,
    post_apply_cache,
    post_apply_outcome,
)

logger = logging.getLogger(__name__)


_PLUGIN_CACHE_REQUIRED_FILES: tuple[str, ...] = (".claude-plugin/plugin.json",)

_PYTHON_RUNTIME_PLUGIN_NAMES: frozenset[str] = frozenset({"agent-toolkit", "agent-toolkit-agy", "agent-toolkit-codex"})
_PYTHON_RUNTIME_PLUGIN_CACHE_REQUIRED_FILES: tuple[str, ...] = ("scripts/launch.py", "scripts/launch.py.lock")

# directory型marketplaceはgitignore対象も導入先へ複製する。
# 導入先ごとに約0.9Gの開発用.venvが増える。 pyfltr: allow-comment(外部制約)
_PLUGIN_CACHE_DEVELOPMENT_ARTIFACTS: tuple[str, ...] = (".venv", ".mypy_cache", ".hypothesis", ".pytest_cache", ".ruff_cache")

_STALE_SOURCE_ENVIRONMENT = Path("agent-toolkit/.venv")

_AUTO_DISABLED_PLUGIN_IDS: frozenset[str] = frozenset(
    {
        "context7@claude-plugins-official",
        "serena@claude-plugins-official",
        "superpowers@claude-plugins-official",
        "security-guidance@claude-plugins-official",
        "pr-review-toolkit@claude-plugins-official",
        "code-simplifier@claude-plugins-official",
        "commit-commands@claude-plugins-official",
        "code-review@claude-plugins-official",
        "claude-md-management@claude-plugins-official",
    }
)

_AUTO_ENABLED_PLUGIN_IDS: frozenset[str] = frozenset(
    {
        "typescript-lsp@claude-plugins-official",
        "skill-creator@claude-plugins-official",
    }
)


def run() -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    external_changed = False
    try:
        initial_enabled = claude_plugin_settings.read_enabled_plugins()
        listing = claude_common.list_plugins()
        external_changed = external_web_guidance.run("claude", listing)
        external_changed = external_pstack.run(listing) or external_changed
        changed, recommendations, disable_failed_count, artifact_failed_count, deferred = _install_plugins(
            initial_enabled, listing
        )
    except claude_plugin_settings.PluginSettingsError as error:
        return post_apply_outcome.PostApplyOutcome(
            failure=str(error),
            next_action=error.next_action,
        )
    except RuntimeError as error:
        logger.warning(
            log_format.format_status("plugins", f"導入または更新をスキップ: {error}。`update-dotfiles`を再実行する"),
        )
        return post_apply_outcome.PostApplyOutcome(changed=external_changed)
    failures: list[str] = []
    if disable_failed_count:
        failures.append(f"外部plugin {disable_failed_count} 件の自動無効化に失敗")
    if artifact_failed_count:
        failures.append(f"plugin cache の開発用生成物 {artifact_failed_count} 件の削除に失敗")
    failure = "、".join(failures) or None
    return post_apply_outcome.PostApplyOutcome(
        changed=changed or external_changed,
        recommendations=tuple(recommendations),
        failure=failure,
        next_action="`update-dotfiles`を再実行して失敗した処理をやり直す。" if failure is not None else None,
        deferred=deferred,
    )


def _install_plugins(
    initial_enabled: dict[str, bool], listing: claude_common.PluginListing | None
) -> tuple[bool, list[str], int, int, bool]:
    if not _prerequisites_ok():
        return False, [], 0, 0, False

    external_changed = _remove_unused_plugins(listing)

    dotfiles_root = common.find_dotfiles_root()
    if dotfiles_root is None:
        logger.info(
            log_format.format_status(
                "plugins",
                "dotfiles ルート (marketplace.json) が見つからずスキップ。`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return external_changed, [], 0, 0, False

    dotfiles_root = codex_plugin_manifests.local_marketplace(dotfiles_root)
    target_versions, deprecated_names = _read_target_info(dotfiles_root)
    if not target_versions and not deprecated_names:
        logger.info(
            log_format.format_status(
                "plugins",
                "marketplace.json に対象 plugin が無いためスキップ。導入対象が無いため対応不要",
            ),
        )
        return external_changed, [], 0, 0, False

    expected = {}
    disabled_ids = []
    for name in target_versions:
        plugin_id = f"{name}@{claude_common.MARKETPLACE_NAME}"
        if plugin_id in initial_enabled:
            expected[name] = initial_enabled[plugin_id]
            if not expected[name]:
                disabled_ids.append(plugin_id)
    failed_operations: dict[str, str] = {}
    try:
        if not claude_marketplace.ensure_marketplace():
            return external_changed, [], 0, 0, False

        raw_data: object = _read_installed_plugins_from_file()
        if raw_data is None:
            raw_data = _get_installed_plugins_raw()
            if raw_data is None:
                logger.warning(
                    log_format.format_status(
                        "plugins",
                        "インストール済み plugin 一覧の取得に失敗したためスキップ。`update-dotfiles`を再実行する",
                    ),
                    extra=log_format.SHOW,
                )
                return external_changed, [], 0, 0, False
        changed, recommendations, disable_failed, artifact_failed, deferred = _sync_plugins(
            dotfiles_root, target_versions, deprecated_names, raw_data, expected, failed_operations
        )
    finally:
        claude_plugin_settings.restore_disabled_plugins(disabled_ids)
    _verify_target_plugins(target_versions, failed_operations, expected)
    return external_changed or changed, recommendations, disable_failed, artifact_failed, deferred


def _sync_plugins(
    dotfiles_root: Path,
    target_versions: dict[str, str],
    deprecated_names: set[str],
    raw_data: object,
    expected: dict[str, bool],
    failed_operations: dict[str, str],
) -> tuple[bool, list[str], int, int, bool]:
    any_change = False

    for name in deprecated_names:
        if _uninstall_deprecated(name, raw_data):
            any_change = True

    installed = _extract_plugin_version_map(raw_data)

    # plugin updateは同じバージョン内の変更を反映しないため、内容差があればinstallで同期する。
    # pyfltr: allow-comment(外部制約)
    is_directory_type = claude_marketplace.is_directory_type_registered()
    if is_directory_type and _remove_stale_source_environment(dotfiles_root):
        any_change = True

    if not is_directory_type and any(
        name in installed and installed[name] != target for name, target in target_versions.items() if target
    ):
        claude_marketplace.refresh_marketplace()

    latest_count = 0
    updated_count = 0
    installed_count = 0
    resynced_count = 0
    cache_check_names: list[str] = []
    for name, target in target_versions.items():
        current = installed.get(name)
        if current is None:
            if _install_plugin(name):
                expected.setdefault(name, True)
                any_change = True
                installed_count += 1
                cache_check_names.append(name)
            else:
                failed_operations[name] = "install"
        elif target and current != target:
            logger.info(log_format.format_status(name, f"更新を検出: {current} -> {target}"))
            if _update_plugin(name):
                any_change = True
                updated_count += 1
                cache_check_names.append(name)
            else:
                failed_operations[name] = "update"
        elif is_directory_type and not _plugin_content_matches(dotfiles_root, name):
            logger.info(
                log_format.format_status(name, f"最新 ({current or '不明'}) のため directory 型キャッシュを再同期"),
            )
            if _install_plugin(name):
                expected.setdefault(name, True)
                any_change = True
                resynced_count += 1
                cache_check_names.append(name)
            else:
                failed_operations[name] = "install"
        else:
            logger.info(log_format.format_status(name, f"最新 ({current or '不明'})"))
            latest_count += 1
            if is_directory_type:
                cache_check_names.append(name)

    # CLI が成功終了しても、同じ version を既に導入済みと判定した場合はキャッシュが検証されない。
    # pyfltr: allow-comment(外部制約)
    cache_deferred = False
    for name in cache_check_names:
        cache_state = _ensure_plugin_cache_complete(name)
        if cache_state == "repaired":
            expected.setdefault(name, True)
            any_change = True
        cache_deferred = cache_deferred or cache_state == "deferred"
    artifact_failed_count = 0
    for name in cache_check_names:
        removed, failed, held = _remove_development_artifacts(name)
        any_change = any_change or removed
        artifact_failed_count += failed
        cache_deferred = cache_deferred or held

    enabled_map = claude_plugin_settings.read_enabled_plugins()
    disabled_count, disable_failed_count = _auto_disable_plugins(raw_data, enabled_map)
    if disabled_count:
        any_change = True
    recommendations = compute_recommended_commands(raw_data, enabled_map)

    failed_count = len(failed_operations) + disable_failed_count
    logger.info(
        log_format.format_status(
            "plugins",
            f"サマリ: 最新 {latest_count} 件 / 更新 {updated_count} 件 / 新規 {installed_count} 件"
            + (f" / 再同期 {resynced_count} 件" if resynced_count else "")
            + (f" / 自動無効化 {disabled_count} 件" if disabled_count else "")
            + (f" / CLI操作の失敗 {failed_count} 件" if failed_count else ""),
        ),
    )
    return any_change, recommendations, disable_failed_count, artifact_failed_count, cache_deferred


def _plugin_content_matches(root: Path, name: str) -> bool:
    marketplace = common.load_json_dict(root / ".claude-plugin" / "marketplace.json")
    entries = marketplace.get("plugins") if marketplace is not None else None
    if not isinstance(entries, list):
        return False
    source = next((item.get("source") for item in entries if isinstance(item, dict) and item.get("name") == name), None)
    if not isinstance(source, str):
        return False
    original = (root / source).resolve()
    installed = _plugin_cache_directory(name)
    if not original.is_relative_to(root.resolve()) or not original.is_dir() or installed is None or not installed.is_dir():
        return False
    return post_apply_cache.fingerprint([original]) == post_apply_cache.fingerprint([installed])


def _remove_unused_plugins(listing: claude_common.PluginListing | None) -> bool:
    changed = False
    if listing is None:
        logger.warning("compact-plusの導入状態を取得できない。update-dotfilesを再実行する")
        return False
    if "compact-plus@compact-plus" in _user_scope_plugin_ids(listing.plugins):
        result = claude_common.run_claude(
            ["plugin", "uninstall", "compact-plus@compact-plus", "--scope=user", "--keep-data"],
            timeout=claude_common.PLUGIN_OPERATION_TIMEOUT,
        )
        if result is None or result.returncode != 0:
            logger.warning("compact-plusの削除に失敗: %s。update-dotfilesを再実行する", common.format_cli_error(result))
            return False
        changed = True
    if _marketplace_entry(listing.marketplaces, "compact-plus") is not None:
        result = claude_common.run_claude(
            ["plugin", "marketplace", "remove", "compact-plus"], timeout=claude_common.PLUGIN_OPERATION_TIMEOUT
        )
        if result is None or result.returncode != 0:
            logger.warning(
                "compact-plusのmarketplace削除に失敗: %s。update-dotfilesを再実行する", common.format_cli_error(result)
            )
        else:
            changed = True
    return changed


def _marketplace_entry(data: object, marketplace_name: str) -> dict[str, object] | None:
    if isinstance(data, dict):
        dict_data = cast("dict[str, object]", data)
        if "marketplaces" in dict_data:
            return _marketplace_entry(dict_data["marketplaces"], marketplace_name)
    if isinstance(data, list):
        for item in cast("list[object]", data):
            if isinstance(item, dict):
                entry = cast("dict[str, object]", item)
                if entry.get("name") == marketplace_name:
                    return entry
    return None


def compute_recommended_commands(raw_data: object, enabled_map: dict[str, bool] | None) -> list[str]:
    installed_ids = _user_scope_plugin_ids(raw_data)
    install_cmds: list[str] = []
    enable_cmds: list[str] = []
    for plugin_id in sorted(_AUTO_ENABLED_PLUGIN_IDS):
        if plugin_id not in installed_ids:
            install_cmds.append(f"claude plugin install {plugin_id} --scope=user")
        elif enabled_map is not None and enabled_map.get(plugin_id) is False:
            enable_cmds.append(f"claude plugin enable {plugin_id} --scope=user")
    return install_cmds + enable_cmds


def _auto_disable_plugins(raw_data: object, enabled_map: dict[str, bool] | None) -> tuple[int, int]:
    installed_ids = _user_scope_plugin_ids(raw_data)
    disabled = 0
    failed = 0
    for plugin_id in sorted(_AUTO_DISABLED_PLUGIN_IDS):
        if plugin_id not in installed_ids:
            continue
        if enabled_map is not None and enabled_map.get(plugin_id) is False:
            continue
        if error := claude_plugin_settings.disable_plugin(plugin_id):
            logger.info(
                log_format.format_status(plugin_id, f"{error}。`claude plugin disable {plugin_id} --scope=user`を実行する"),
                extra=log_format.SHOW,
            )
            failed += 1
        else:
            logger.info(log_format.format_status(plugin_id, "推奨設定に従って無効化しました"))
            disabled += 1
    return disabled, failed


def _user_scope_plugin_ids(raw_data: object) -> set[str]:
    if not isinstance(raw_data, list):
        return set()
    ids: set[str] = set()
    for item in cast("list[object]", raw_data):
        if not isinstance(item, dict):
            continue
        entry = cast("dict[str, object]", item)
        if entry.get("scope") not in (None, "user"):
            continue
        plugin_id = entry.get("id")
        if isinstance(plugin_id, str):
            ids.add(plugin_id)
    return ids


def _read_installed_plugins_from_file() -> list[dict[str, object]] | None:
    try:
        data = json.loads(claude_common.INSTALLED_PLUGINS_PATH.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        return None
    result: list[dict[str, object]] = []
    for key, entries in plugins.items():
        if not isinstance(key, str) or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            item: dict[str, object] = {"id": key}
            for field in ("scope", "version", "projectPath"):
                if field in entry:
                    item[field] = entry[field]
            result.append(item)
    return result


def _prerequisites_ok() -> bool:
    if claude_common.resolve_claude() is None:
        logger.info(
            log_format.format_status(
                "plugins",
                "claude CLI 未検出のためスキップ。`update-dotfiles`を再実行してClaude Codeを導入する",
            ),
            extra=log_format.SHOW,
        )
        return False
    if common.resolve_executable("uv", preferred_directories=(Path.home() / ".local" / "bin",)) is None:
        logger.warning(
            log_format.format_status(
                "plugins",
                "uv CLI 未検出のためスキップ (plugin hook はuvプロジェクトを使う)。"
                "https://docs.astral.sh/uv/getting-started/installation/ "
                "の手順でuvを導入して`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return False
    return True


def _get_installed_plugins_raw() -> object | None:
    result = claude_common.run_claude(["plugin", "list", "--json"])
    if result is None or result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        logger.info(
            log_format.format_status(
                "plugins",
                "`claude plugin list --json` の出力 JSON を解析できませんでした。"
                "`claude plugin list --json`の出力を確認して`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return None


def _extract_plugin_version_map(data: object) -> dict[str, str]:
    if isinstance(data, dict):
        dict_data = cast("dict[str, object]", data)
        if "plugins" in dict_data:
            return _extract_plugin_version_map(dict_data["plugins"])
        return {key: "" for key in dict_data if isinstance(key, str)}
    if isinstance(data, list):
        list_data = cast("list[object]", data)
        versions: dict[str, str] = {}
        for item in list_data:
            if isinstance(item, dict):
                item_dict = cast("dict[str, object]", item)

                if item_dict.get("scope") not in (None, "user"):
                    continue
                name = _name_from_entry(item_dict)
                if name is not None:
                    raw_version = item_dict.get("version")
                    versions[name] = raw_version if isinstance(raw_version, str) else ""
        return versions
    return {}


def _name_from_entry(entry: dict[str, object]) -> str | None:
    raw_id = entry.get("id")
    if isinstance(raw_id, str):
        plugin_name, separator, marketplace = raw_id.partition("@")
        return plugin_name if not separator or marketplace == claude_common.MARKETPLACE_NAME else None
    name = entry.get("name")
    if isinstance(name, str):
        return name
    return None


def _read_target_info(dotfiles_root: Path) -> tuple[dict[str, str], set[str]]:
    manifest = dotfiles_root / ".claude-plugin" / "marketplace.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(
            log_format.format_status(
                "plugins",
                f"marketplace.json の読み込みに失敗: {e}。"
                f"{manifest}の読み取り権限とJSONの書式を修正して`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return {}, set()
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, list):
        return {}, set()
    targets: dict[str, str] = {}
    deprecated: set[str] = set()
    for entry in plugins:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        version = entry.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        keywords = entry.get("keywords")
        if isinstance(keywords, list) and "deprecated" in keywords:
            deprecated.add(name)
        else:
            targets[name] = version
    return targets, deprecated


def _is_installed(name: str, raw_data: object) -> bool:
    if not isinstance(raw_data, list):
        return False
    for item in cast("list[object]", raw_data):
        if isinstance(item, dict) and _name_from_entry(cast("dict[str, object]", item)) == name:
            return True
    return False


def _uninstall_deprecated(name: str, raw_data: object) -> bool:
    """`claude plugin uninstall`は導入先の実体を削除せず孤立として残し、永続データ領域（`plugins/data/<id>/`）を削除する
    （Claude Code 2.1.303の隔離環境での観測）。
    稼働中のセッションのhook・MCPが使い続けるデータ領域を削除しないよう、`--keep-data`で残す。
    pyfltr: allow-comment(外部制約)
    """
    if not _is_installed(name, raw_data):
        return False
    result = claude_common.run_claude(["plugin", "uninstall", f"{name}@{claude_common.MARKETPLACE_NAME}", "--keep-data"])
    if result is not None and result.returncode == 0:
        logger.info(log_format.format_status(name, "deprecated のためアンインストールしました"))
        return True
    logger.warning(
        log_format.format_status(
            name,
            f"アンインストールに失敗: {common.format_cli_error(result)}。"
            f"`claude plugin uninstall {name}@{claude_common.MARKETPLACE_NAME} --keep-data`を実行する",
        ),
        extra=log_format.SHOW,
    )
    return False


def _plugin_cache_parent(name: str) -> Path:
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError("plugin名が不正")
    return (claude_common.INSTALLED_PLUGINS_PATH.parent / "cache" / claude_common.MARKETPLACE_NAME / name).resolve()


def _in_plugin_cache(directory: Path, plugin_dir: Path) -> bool:
    root = (claude_common.INSTALLED_PLUGINS_PATH.parent / "cache").resolve()
    return root in plugin_dir.parents and directory.parent.resolve() == plugin_dir and directory.resolve().parent == plugin_dir


def _change_plugin(name: str, operation: str, completed: str, *options: str) -> bool:
    plugin_dir = _plugin_cache_parent(name)
    command = ["plugin", operation, f"{name}@{claude_common.MARKETPLACE_NAME}", "--scope=user"]
    with claude_plugin_references.cache_lock(plugin_dir):
        result = claude_common.run_claude([*command, *options], timeout=claude_common.PLUGIN_OPERATION_TIMEOUT)
        if result is None or result.returncode != 0:
            logger.warning(
                log_format.format_status(
                    name,
                    f"{operation} に失敗: {common.format_cli_error(result)}。`claude {' '.join(command)}`を実行する",
                ),
                extra=log_format.SHOW,
            )
            return False
        current = _plugin_cache_directory(name)
        if current is not None and _in_plugin_cache(current, plugin_dir):
            claude_plugin_references.mark_current(current)
        logger.info(log_format.format_status(name, completed))
        return True


def _install_plugin(name: str) -> bool:
    return _change_plugin(name, "install", "インストールしました", "-y")


def _update_plugin(name: str) -> bool:
    return _change_plugin(name, "update", "更新しました")


def _plugin_cache_directory(name: str) -> Path | None:
    try:
        data = json.loads(claude_common.INSTALLED_PLUGINS_PATH.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return None
    plugins = data.get("plugins") if isinstance(data, dict) else None
    entries = plugins.get(f"{name}@{claude_common.MARKETPLACE_NAME}") if isinstance(plugins, dict) else None
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("scope") not in (None, "user"):
            continue
        install_path = entry.get("installPath")
        if isinstance(install_path, str) and install_path:
            return Path(install_path).expanduser()
    return None


def _plugin_cache_required_files(name: str) -> tuple[str, ...]:
    if name in _PYTHON_RUNTIME_PLUGIN_NAMES:
        return _PYTHON_RUNTIME_PLUGIN_CACHE_REQUIRED_FILES + _PLUGIN_CACHE_REQUIRED_FILES
    return _PLUGIN_CACHE_REQUIRED_FILES


def _missing_plugin_cache_files(name: str, cache_dir: Path) -> list[str]:
    return [relative for relative in _plugin_cache_required_files(name) if not (cache_dir / relative).is_file()]


def _ensure_plugin_cache_complete(name: str) -> Literal["unchanged", "repaired", "deferred"]:
    """`claude plugin install/update` は同じ version の plugin を既に導入済みと判定した場合にキャッシュを検証せずスキッ
    プするため、CLI の終了コード 0 はキャッシュの完全性を含意しない。 pyfltr: allow-comment(外部制約)
    """
    plugin_dir = _plugin_cache_parent(name)
    with claude_plugin_references.cache_lock(plugin_dir):
        cache_dir = _plugin_cache_directory(name)
        if cache_dir is None:
            source = log_format.home_short(claude_common.INSTALLED_PLUGINS_PATH)
            logger.warning(
                log_format.format_status(
                    name,
                    f"plugin cache の導入先を {source} から解決できず検査を省略。"
                    "`claude plugin list --json`でこのpluginの導入状態を確認して`update-dotfiles`を再実行する",
                ),
            )
            return "unchanged"
        if not _in_plugin_cache(cache_dir, plugin_dir):
            logger.info(
                log_format.format_status(
                    name,
                    f"確保した plugin cache の直下にない導入先のため検査を省略: {log_format.home_short(cache_dir)}。",
                ),
            )
            return "unchanged"
        try:
            claude_plugin_references.mark_current(cache_dir)
        except OSError as error:
            logger.warning(
                log_format.format_status(
                    name,
                    f"導入済みキャッシュの保持者記録を失効できず修復を延期: {error}。"
                    "導入先の書込権限を確認してupdate-dotfilesを再実行してください。",
                )
            )
            return "deferred"
        missing = _missing_plugin_cache_files(name, cache_dir)
        if not missing:
            return "unchanged"
        reasons = claude_plugin_references.holding_reasons(claude_plugin_references.scan(), cache_dir)
        if reasons:
            logger.warning(
                log_format.format_status(
                    name,
                    f"plugin cache に {', '.join(missing)} がありませんが、稼働中の参照があるため修復を延期しました"
                    f"（{'、'.join(reasons)}）。導入先 {log_format.home_short(cache_dir)} を削除せず保持しています。"
                    + "更新担当はセッションの終了を待ち、稼働中の参照がなくなってから`update-dotfiles`を再実行する。",
                ),
            )
            return "deferred"
        logger.info(
            log_format.format_status(
                name,
                f"plugin cache に {', '.join(missing)} が無いため削除して再インストールします: "
                f"{log_format.home_short(cache_dir)}。"
                "対応不要（処理は継続した）",
            ),
        )
        shutil.rmtree(cache_dir, ignore_errors=True)
        if not _install_plugin(name):
            message = f"plugin cache の修復インストールに失敗しました: {log_format.home_short(cache_dir)}"
            raise RuntimeError(f"{name}: {message}")
        repaired_dir = _plugin_cache_directory(name) or cache_dir
        if not _in_plugin_cache(repaired_dir, plugin_dir):
            logger.warning(
                log_format.format_status(
                    name,
                    "再インストール後の導入先が確保した plugin cache の直下にないため検査を延期: "
                    f"{log_format.home_short(repaired_dir)}。"
                    "`claude plugin list --json`でこのpluginの導入状態を確認して`update-dotfiles`を再実行する",
                ),
            )
            return "deferred"
        missing = _missing_plugin_cache_files(name, repaired_dir)
        if missing:
            command = f"claude plugin install {name}@{claude_common.MARKETPLACE_NAME} --scope=user -y"
            message = (
                f"再インストール後も plugin cache に {', '.join(missing)} がありません: "
                f"{log_format.home_short(repaired_dir)} (確認手順: このディレクトリを削除して `{command}` を実行する)"
            )
            raise RuntimeError(f"{name}: {message}")
        logger.info(log_format.format_status(name, "plugin cache の欠落を再インストールで解消しました"))
        return "repaired"


def _remove_development_artifacts(name: str) -> tuple[bool, int, bool]:
    cache_dir = _plugin_cache_directory(name)
    if cache_dir is None or not _in_plugin_cache(cache_dir, _plugin_cache_parent(name)):
        return False, 0, False
    targets = [
        cache_dir / artifact
        for artifact in _PLUGIN_CACHE_DEVELOPMENT_ARTIFACTS
        if (cache_dir / artifact).is_dir() and not (cache_dir / artifact).is_symlink()
    ]
    if not targets:
        return False, 0, False
    processes = claude_plugin_references.scan()
    removed = False
    failed = 0
    held = False
    for target in targets:
        short = log_format.home_short(target)
        reasons = claude_plugin_references.holding_reasons(processes, target, sessions_may_reference=False)
        if reasons:
            held = True
            logger.warning(
                log_format.format_status(
                    name,
                    f"plugin cache の開発用生成物 {short} を参照中のため削除を延期しました（{'、'.join(reasons)}）。"
                    + "更新担当は参照の終了を待って`update-dotfiles`を再実行する。",
                ),
            )
            continue
        try:
            shutil.rmtree(target)
        except OSError as error:
            failed += 1
            logger.warning(
                log_format.format_status(
                    name,
                    f"plugin cache の開発用生成物 {short} を削除できません: {error}。"
                    "権限と使用中のプロセスを確認して`update-dotfiles`を再実行する",
                ),
            )
            continue
        removed = True
        logger.info(log_format.format_status(name, f"plugin cache の開発用生成物を削除しました: {short}"))
    return removed, failed, held


def _remove_stale_source_environment(dotfiles_root: Path) -> bool:
    target = dotfiles_root / _STALE_SOURCE_ENVIRONMENT
    if target.is_symlink() or not (target / "pyvenv.cfg").is_file():
        return False
    short = log_format.home_short(target)
    references = claude_plugin_references.direct_references(claude_plugin_references.scan(), target)
    if references:
        logger.warning(
            log_format.format_status(
                "plugins",
                f"配布元の仮想環境 {short} を参照中のため削除を延期しました（{'、'.join(references)}）。"
                "更新担当は参照の終了を待って`update-dotfiles`を再実行する。",
            ),
        )
        return False
    try:
        shutil.rmtree(target)
    except OSError as error:
        logger.warning(
            log_format.format_status(
                "plugins",
                f"配布元に残った仮想環境 {short} を削除できません: {error}。"
                "権限と使用中のプロセスを確認して`update-dotfiles`を再実行する",
            ),
        )
        return False
    logger.info(log_format.format_status("plugins", f"配布元に残った仮想環境を削除しました: {short}"))
    return True


def _verify_target_plugins(
    target_versions: dict[str, str], failed_operations: dict[str, str], expected_enabled: dict[str, bool]
) -> None:
    raw_data: object = _read_installed_plugins_from_file()
    if raw_data is None:
        raw_data = _get_installed_plugins_raw()
    if raw_data is None:
        raise RuntimeError("install後のplugin一覧を取得できませんでした")
    installed = _extract_plugin_version_map(raw_data)
    enabled = claude_plugin_settings.read_enabled_plugins()
    missing: list[str] = []
    mismatched: list[str] = []
    setting_mismatches: list[str] = []
    for name, target in sorted(target_versions.items()):
        if name not in installed:
            missing.append(name)
        elif target and installed[name] != target:
            mismatched.append(f"{name} ({installed[name]} != {target})")
        elif name not in failed_operations:
            plugin_id = f"{name}@{claude_common.MARKETPLACE_NAME}"

            if name in expected_enabled or plugin_id in enabled:
                expected = expected_enabled.get(name, True)
                if enabled.get(plugin_id) is not expected:
                    setting_mismatches.append(f"{plugin_id} (期待値: {str(expected).lower()})")
    failures: list[str] = []
    if failed_operations:
        operations = ", ".join(f"{name} ({operation})" for name, operation in failed_operations.items())
        failures.append(f"CLI失敗: {operations}")
    if missing:
        failures.append(f"未インストール: {', '.join(missing)}")
    if mismatched:
        failures.append(f"バージョン不一致: {', '.join(mismatched)}")
    if setting_mismatches:
        failures.append(f"enabledPlugins の設定不一致: {', '.join(setting_mismatches)}")
        raise claude_plugin_settings.PluginSettingsError(
            " / ".join(failures), "~/.claude/settings.json の enabledPlugins で対象pluginの設定を確認する。"
        )
    if failures:
        message = " / ".join(failures)
        raise RuntimeError(f"Claude Code pluginのinstall後の状態検証に失敗しました: {message}")
    logger.info(log_format.format_status("plugins", "install後の導入状態と設定を確認しました"))
