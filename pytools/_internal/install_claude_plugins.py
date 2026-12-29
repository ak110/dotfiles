import json
import logging
from pathlib import Path
from typing import cast

from agent_toolkit._common import dotfiles_mode

from pytools._internal import (
    claude_common,
    claude_marketplace,
    claude_plugin_settings,
    codex_plugin_manifests,
    common,
    external_pstack,
    external_web_guidance,
    log_format,
    post_apply_outcome,
    setup_claude_cli,
)

logger = logging.getLogger(__name__)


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
        changed, recommendations, disable_failed_count = _install_plugins(initial_enabled, listing)
    except claude_plugin_settings.PluginSettingsError as error:
        return post_apply_outcome.PostApplyOutcome(
            changed=external_changed,
            failure=str(error),
            next_action=error.next_action,
        )
    except RuntimeError as error:
        return post_apply_outcome.PostApplyOutcome(
            changed=external_changed,
            failure=str(error),
            next_action="表示された原因を解消して`update-dotfiles`を再実行する",
        )
    failure = f"外部プラグイン {disable_failed_count} 件の自動無効化に失敗" if disable_failed_count else None
    return post_apply_outcome.PostApplyOutcome(
        changed=changed or external_changed,
        recommendations=tuple(recommendations),
        failure=failure,
        next_action="`update-dotfiles`を再実行して失敗した処理をやり直す。" if failure is not None else None,
    )


def _install_plugins(
    initial_enabled: dict[str, bool], listing: claude_common.PluginListing | None
) -> tuple[bool, list[str], int]:
    if not _prerequisites_ok():
        return False, [], 0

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
        return external_changed, [], 0

    dotfiles_root = codex_plugin_manifests.local_marketplace(dotfiles_root)
    target_versions, deprecated_names = _read_target_info(dotfiles_root)
    if not target_versions and not deprecated_names:
        logger.info(
            log_format.format_status(
                "plugins",
                "marketplace.json に対象プラグインが無いためスキップ。導入対象が無いため対応不要",
            ),
        )
        return external_changed, [], 0

    expected = {}
    disabled_ids = []
    for name in target_versions:
        plugin_id = f"{name}@{claude_common.MARKETPLACE_NAME}"
        if plugin_id in initial_enabled:
            expected[name] = initial_enabled[plugin_id]
            if not expected[name]:
                disabled_ids.append(plugin_id)
    listed = listing if claude_marketplace.is_directory_type_registered() else None
    try:
        if not claude_marketplace.ensure_marketplace():
            raise RuntimeError("マーケットプレイスを登録できないため、管理対象のプラグインを更新できない")

        plugins = listed.plugins if listed is not None else _list_installed()
        cli_problem = None
        if _needs_newer_cli(plugins, target_versions):
            cli_problem = setup_claude_cli.install_latest()
            plugins = _list_installed()
        changed, failed_installs = _sync_plugins(target_versions, deprecated_names, plugins, expected)
        if changed:
            plugins = _list_installed()
        enabled_map = claude_plugin_settings.read_enabled_plugins()
        disabled_count, disable_failed_count = _auto_disable_plugins(plugins, enabled_map)
        recommendations = compute_recommended_commands(plugins, enabled_map)
    finally:
        claude_plugin_settings.restore_disabled_plugins(disabled_ids)
    _verify_target_plugins(plugins, target_versions, failed_installs, expected, cli_problem)
    return external_changed or changed or disabled_count > 0, recommendations, disable_failed_count


def _sync_plugins(
    target_versions: dict[str, str], deprecated_names: set[str], plugins: list[object], expected: dict[str, bool]
) -> tuple[bool, list[str]]:
    """`directory`型のマーケットプレイスでは、Claude Codeは配布元のフォルダーから直接読み込む。
    `source`の切り替えだけで次の会話から新しいバージョンになるため、導入済みのプラグインには何もしない。
    `claude plugin update`は、読まれない写しを作る（2.1.358で観測）。 pyfltr: allow-comment(外部制約)
    """
    changed = False
    for name in deprecated_names:
        changed = _uninstall_deprecated(name, plugins) or changed
    installed = _installed_versions(plugins)
    failed: list[str] = []
    for name in target_versions:
        if name in installed:
            logger.info(log_format.format_status(name, f"導入済み ({installed[name] or '不明'})"))
        elif _install_plugin(name):
            expected.setdefault(name, True)
            changed = True
        else:
            failed.append(name)
    return changed, failed


def _needs_newer_cli(plugins: list[object], target_versions: dict[str, str]) -> bool:
    return any(
        target and _name_from_entry(entry) == name and "folderVersion" not in entry and entry.get("version") != target
        for entry in _user_scope_entries(plugins)
        for name, target in target_versions.items()
    )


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
                "compact-plusのマーケットプレイス削除に失敗: %s。update-dotfilesを再実行する", common.format_cli_error(result)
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


def compute_recommended_commands(plugins: object, enabled_map: dict[str, bool] | None) -> list[str]:
    installed_ids = _user_scope_plugin_ids(plugins)
    install_cmds: list[str] = []
    enable_cmds: list[str] = []
    for plugin_id in sorted(_AUTO_ENABLED_PLUGIN_IDS):
        if plugin_id not in installed_ids:
            install_cmds.append(f"claude plugin install {plugin_id} --scope=user")
        elif enabled_map is not None and enabled_map.get(plugin_id) is False:
            enable_cmds.append(f"claude plugin enable {plugin_id} --scope=user")
    return install_cmds + enable_cmds


def _auto_disable_plugins(plugins: object, enabled_map: dict[str, bool] | None) -> tuple[int, int]:
    installed_ids = _user_scope_plugin_ids(plugins)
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


def _user_scope_entries(plugins: object) -> list[dict[str, object]]:
    if not isinstance(plugins, list):
        return []
    entries = [cast("dict[str, object]", item) for item in cast("list[object]", plugins) if isinstance(item, dict)]
    return [entry for entry in entries if entry.get("scope") in (None, "user")]


def _user_scope_plugin_ids(plugins: object) -> set[str]:
    return {plugin_id for entry in _user_scope_entries(plugins) if isinstance(plugin_id := entry.get("id"), str)}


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
    if common.resolve_uv_path() is None:
        logger.warning(
            log_format.format_status(
                "plugins",
                "uv CLI 未検出のためスキップ (プラグインフックはuvプロジェクトを使う)。"
                "https://docs.astral.sh/uv/getting-started/installation/ "
                "の手順でuvを導入して`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return False
    return True


def _list_installed() -> list[object]:
    result = claude_common.run_claude(["plugin", "list", "--json"])
    try:
        data = json.loads(result.stdout) if result is not None and result.returncode == 0 else None
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, list):
        raise RuntimeError(
            "インストール済みプラグイン一覧を取得できないため、管理対象のプラグインを確かめられない: "
            f"{common.format_cli_error(result)}。`claude plugin list --json`の出力を確認する"
        )
    return data


def _installed_versions(plugins: list[object]) -> dict[str, str]:
    versions: dict[str, str] = {}
    for entry in _user_scope_entries(plugins):
        name = _name_from_entry(entry)
        if name is not None:
            version = entry.get("folderVersion", entry.get("version"))
            versions[name] = version if isinstance(version, str) else ""
    return versions


def _name_from_entry(entry: dict[str, object]) -> str | None:
    raw_id = entry.get("id")
    if not isinstance(raw_id, str):
        return None
    name, _, marketplace = raw_id.partition("@")
    return name if marketplace == claude_common.MARKETPLACE_NAME else None


def _read_target_info(dotfiles_root: Path) -> tuple[dict[str, str], set[str]]:
    manifest = dotfiles_root / ".claude-plugin" / "marketplace.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise RuntimeError(f"marketplace.json の読み込みに失敗: {e}。{manifest}の読み取り権限とJSONの書式を確認する") from e
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, list):
        raise RuntimeError(f"marketplace.json に`plugins`の一覧がない: {manifest}")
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


def _is_installed(name: str, plugins: list[object]) -> bool:
    return any(isinstance(item, dict) and _name_from_entry(cast("dict[str, object]", item)) == name for item in plugins)


def _uninstall_deprecated(name: str, plugins: list[object]) -> bool:
    """`claude plugin uninstall`は導入先の実体を削除せず孤立として残し、永続データ領域（`plugins/data/<id>/`）を削除する
    （Claude Code 2.1.303の隔離環境での観測）。
    稼働中のセッションのフック・MCPが使い続けるデータ領域を削除しないよう、`--keep-data`で残す。
    pyfltr: allow-comment(外部制約)
    """
    if not _is_installed(name, plugins):
        return False
    result = claude_common.run_claude(
        ["plugin", "uninstall", f"{name}@{claude_common.MARKETPLACE_NAME}", "--scope=user", "--keep-data"]
    )
    if result is not None and result.returncode == 0:
        logger.info(log_format.format_status(name, "deprecated のためアンインストールしました"))
        return True
    logger.warning(
        log_format.format_status(
            name,
            f"アンインストールに失敗: {common.format_cli_error(result)}。"
            f"`claude plugin uninstall {name}@{claude_common.MARKETPLACE_NAME} --scope=user --keep-data`を実行する",
        ),
        extra=log_format.SHOW,
    )
    return False


def _install_plugin(name: str) -> bool:
    command = ["plugin", "install", f"{name}@{claude_common.MARKETPLACE_NAME}", "--scope=user", "-y"]
    result = claude_common.run_claude(command, timeout=claude_common.PLUGIN_OPERATION_TIMEOUT)
    if result is None or result.returncode != 0:
        logger.warning(
            log_format.format_status(
                name,
                f"インストールに失敗: {common.format_cli_error(result)}。`claude {' '.join(command)}`を実行する",
            ),
            extra=log_format.SHOW,
        )
        return False
    logger.info(log_format.format_status(name, "インストールしました"))
    return True


def _verify_target_plugins(
    plugins: list[object],
    target_versions: dict[str, str],
    failed_installs: list[str],
    expected_enabled: dict[str, bool],
    cli_problem: setup_claude_cli.Problem | None,
) -> None:
    old_cli = _needs_newer_cli(plugins, target_versions)
    installed = _installed_versions(plugins)
    enabled = claude_plugin_settings.read_enabled_plugins()
    missing: list[str] = []
    mismatched: list[str] = []
    setting_mismatches: list[str] = []
    for name, target in sorted(target_versions.items()):
        if name not in installed:
            missing.append(name)
        elif target and installed[name] != target:
            mismatched.append(f"{name} (今: {installed[name] or '不明'}、期待: {target})")
        elif name not in failed_installs:
            plugin_id = f"{name}@{claude_common.MARKETPLACE_NAME}"

            if name in expected_enabled or plugin_id in enabled:
                expected = expected_enabled.get(name, True)
                if enabled.get(plugin_id) is not expected:
                    setting_mismatches.append(f"{plugin_id} (期待値: {str(expected).lower()})")
    failures: list[str] = []
    next_action = "表示された原因を解消して`update-dotfiles`を再実行する"
    if old_cli:
        problem = cli_problem or setup_claude_cli.Problem(
            "`claude update`の後も古いまま", "`claude install latest`を実行してから`update-dotfiles`を再実行する"
        )
        failures.append(f"Claude Codeが古いため、プラグインの更新を確かめられない（{problem.reason}）")
        next_action = problem.next_action
    if failed_installs:
        failures.append(f"CLI失敗: {', '.join(f'{name} (install)' for name in failed_installs)}")
    if missing:
        failures.append(f"未インストール: {', '.join(missing)}")
    if mismatched and not old_cli:
        failures.append(f"プラグインのバージョンが違う: {', '.join(mismatched)}")
        next_action = (
            f"`claude plugin marketplace update {claude_common.MARKETPLACE_NAME}`を実行してから`update-dotfiles`を再実行する"
        )
    if setting_mismatches:
        failures.append(f"enabledPlugins の設定不一致: {', '.join(setting_mismatches)}")
        if not old_cli:
            next_action = (
                f"{log_format.home_short(claude_common.SETTINGS_JSON_PATH)} の enabledPlugins で対象プラグインの設定を確認する"
            )
    if failures:
        raise claude_plugin_settings.PluginSettingsError(" / ".join(failures), next_action)
    logger.info(log_format.format_status("plugins", "インストール後の導入状態と設定を確認しました"))
