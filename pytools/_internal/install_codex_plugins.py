"""dotfiles同梱のCodex pluginを自動導入・更新する。"""

import contextvars
import json
import logging
import os
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from agent_toolkit._common import commit_hook_environment, dotfiles_mode, host_homes, plugin_manifest, private_directory

from pytools._internal import (
    codex_hook_trust,
    codex_plugin_cache,
    codex_plugin_manifests,
    codex_processes,
    common,
    external_web_guidance,
    log_format,
    post_apply_outcome,
)

logger = logging.getLogger(__name__)
CODEX_HOME = Path.home() / ".codex"
_TIMEOUT = 60.0
# 失敗の原因はCLIの出力の末尾にあるため、ログへ残す量を末尾から制限する。  # pyfltr: allow-comment
_FAILURE_OUTPUT_LIMIT = 2000
# nativeのoperation lock最大375秒、停止猶予最大300秒、強制終了確認10秒、起動30秒と応答の余裕。
# https://github.com/openai/codex/tree/rust-v0.166.0/codex-rs/app-server-daemon
_SAVED_CACHE_RETRY = (
    "次回のupdate-dotfilesが退避先から戻します。解消しない場合は退避先を変更せず、"
    "表示された内容とパスをdotfilesの作者へ報告してください。"
)

# 失敗の診断は非0終了・中断・起動失敗のどれでも`codex`の行として永続ログに残る。  # pyfltr: allow-comment
_PLUGIN_ADD_DIAGNOSTIC = "原因はupdate-dotfiles logsで、`plugin add`を含む`codex`の行を確認してください。"

_CODEX_PLUGIN_RESTART_NOTICE = post_apply_outcome.PostApplyNotice(
    message=(
        "Codex pluginを変更した。app-server daemonは自動再起動しない。"
        "更新を担当するエージェント: "
        "対象daemonの全クライアントを管理できる保守時間に、新規接続を止め、すべての進行中の作業が終わるまで待つ。"
        "その後に次のコマンドを実行する。daemonへの接続を判定し、接続が無ければ再起動して"
        "終了コード0を返す（daemonが停止中なら再起動せず0）。"
        "接続があるか無接続を確定できなければ、接続元か理由と次の操作を示して再起動せず終了コード2を返すため、延期して示された時機に再実行する。"
        "Codexの会話から実行した場合は実行元の接続を分けて示し、実行元だけなら再起動しない。"
        "判定だけを行うには`--check`を付ける。手段と制約はdocs/guide/codex-guide.mdの「プラグイン更新の反映」にある。"
        "ユーザーに再起動を依頼しない。"
    ),
    command="codex-daemon-restart",
    warning=False,
)
_CODEX_EXECUTABLE: contextvars.ContextVar[Path] = contextvars.ContextVar("codex_executable", default=Path("codex"))

# Codexでは使用しないため、導入済みなら除去するプラグイン。
_UNUSED_PLUGINS: tuple[str, ...] = ("compact-plus@compact-plus",)
_MANAGED_PLUGINS: tuple[str, ...] = ("agent-basics", "agent-toolkit")


def _run(args: list[str]) -> subprocess.CompletedProcess[str] | None:
    result = common.run_subprocess([str(_CODEX_EXECUTABLE.get()), *args], timeout=_TIMEOUT, tag="codex")
    if result is not None and result.returncode != 0:
        # 呼び出し元の警告は失敗だけを伝えるため、Codexが示した原因をログへ残す。  # pyfltr: allow-comment
        output = "\n".join(text.strip() for text in (result.stdout, result.stderr) if text and text.strip())
        logger.info(
            log_format.format_status(
                "codex", f"exit {result.returncode}: {' '.join(args)}: {output[-_FAILURE_OUTPUT_LIMIT:] or '（出力なし）'}"
            ),
            extra=log_format.LOG_ONLY,
        )
    return result


def _codex_json(args: list[str]) -> dict[str, Any] | None:
    result = _run(args)
    if result is None or result.returncode != 0:
        return None
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def plugin_list_args(marketplace: str) -> list[str]:
    """対象を指定したmarketplaceに限定してplugin一覧をJSONで取得する`codex`の引数を返す。

    marketplaceを指定しない`codex plugin list`はリモートカタログ（chatgpt.com）へ接続して応答を待つ。
    codex-cli 0.165.0では、応答しないプロキシ経由で約30秒かかり、`--marketplace`を付けると接続せず0.1秒で終わった。
    導入状態の確認に必要なのは対象marketplaceのローカル状態だけなので、引数にmarketplace名を必須とする。
    """
    return ["plugin", "list", "--json", "--marketplace", marketplace]


def _marketplace_of(plugin_id: str) -> str:
    return plugin_id.rpartition("@")[2]


def _command(args: list[str]) -> bool:
    result = _run(args)
    return result is not None and result.returncode == 0


def _hooks_list(*, registration: tuple[str, Path, str] | None = None) -> dict[str, Any] | None:
    try:
        with common.process_scope(
            [str(_CODEX_EXECUTABLE.get()), "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            close_streams=False,
        ) as process:
            return codex_hook_trust.query_hooks(process, timeout=_TIMEOUT, registration=registration)
    except OSError:
        return None


def _target(root: Path, expected_name: str = "agent-toolkit") -> tuple[str, str, str] | None:
    try:
        marketplace = json.loads((root / ".agents/plugins/marketplace.json").read_text(encoding="utf-8"))
        if not isinstance(marketplace, dict):
            return None
        marketplace_name = marketplace["name"]
        entries = marketplace["plugins"]
        if not isinstance(entries, list):
            return None
        entry = next(
            (item for item in entries if isinstance(item, dict) and item.get("name") == expected_name),
            None,
        )
        source = entry.get("source") if isinstance(entry, dict) else None
        if not isinstance(source, dict) or source.get("source") != "local" or not isinstance(source.get("path"), str):
            return None
        plugin_root = (root / source["path"]).resolve()
        plugin_root.relative_to(root.resolve())
        plugin = plugin_manifest.load(plugin_root, relative=Path(".codex-plugin/plugin.json"))
        if plugin is None:
            return None
        plugin_name = plugin["name"]
        version = plugin["version"]
        if not all(isinstance(value, str) for value in (marketplace_name, plugin_name, version)):
            return None
        if (
            not isinstance(entry, dict)
            or entry.get("name") != plugin_name
            or plugin_name != expected_name
            or not codex_plugin_cache.valid_version_name(version)
        ):
            return None
        return marketplace_name, plugin_name, version
    except OSError, json.JSONDecodeError, KeyError, IndexError, StopIteration, TypeError:
        return None


def _plugin_source(root: Path, marketplace_name: str, plugin_name: str) -> Path | None:
    try:
        marketplace = json.loads((root / ".agents/plugins/marketplace.json").read_text(encoding="utf-8"))
        if not isinstance(marketplace, dict):
            return None
        if marketplace.get("name") != marketplace_name:
            return None
        entries = marketplace.get("plugins")
        if not isinstance(entries, list):
            return None
        entry = next(
            (item for item in entries if isinstance(item, dict) and item.get("name") == plugin_name),
            None,
        )
        if not isinstance(entry, dict):
            return None
        source = entry.get("source")
        if not isinstance(source, dict):
            return None
        if source.get("source") != "local" or not isinstance(source.get("path"), str):
            return None
        candidate = (root / source["path"]).resolve()
        candidate.relative_to(root.resolve())
        return candidate
    except OSError, json.JSONDecodeError, KeyError, IndexError, StopIteration, TypeError, ValueError:
        return None


def _marketplace_root(data: dict[str, Any], name: str) -> Path | None:
    """公開されたlocal sourceを登録元とし、Codexが複製した表示用rootと区別する。"""
    for item in data.get("marketplaces", []):
        if item.get("name") == name and isinstance(item.get("root"), str):
            source = item.get("marketplaceSource")
            if isinstance(source, dict) and source.get("sourceType") == "local" and isinstance(source.get("source"), str):
                original = Path(source["source"])
                if original.is_absolute():
                    return original.resolve()
            return Path(item["root"]).resolve()
    return None


def _migrate_cached_marketplace(root: Path, name: str, registered_root: Path) -> bool:
    """CodexのGit複製を使う既存登録をlocal配布元へ移し、追加失敗時は元の登録を復元する。"""
    if root.name == codex_plugin_manifests.LOCAL_MARKETPLACE and registered_root == root.parent.resolve():
        restore = ["plugin", "marketplace", "add", str(registered_root)]
        return _replace_marketplace(root, name, restore)
    if not registered_root.is_relative_to((_codex_home() / ".tmp" / "marketplaces").resolve()):
        return False
    source = common.read_settings_text(_codex_home() / "config.toml")
    if source is None:
        return False
    config = tomllib.loads(source.removeprefix("\ufeff"))
    original = config.get("marketplaces", {}).get(name)
    if not isinstance(original, dict) or original.get("source_type") != "git" or not isinstance(original.get("source"), str):
        return False
    if set(original) - {"source_type", "source", "ref", "sparse_paths"}:
        raise RuntimeError("marketplace登録に未対応の設定があるため、元の登録を保持した")
    restore = ["plugin", "marketplace", "add", original["source"]]
    if reference := original.get("ref"):
        if not isinstance(reference, str):
            raise RuntimeError("marketplaceのrefが文字列ではないため元の登録を保持した")
        restore.extend(("--ref", reference))
    sparse_paths = original.get("sparse_paths", [])
    if not isinstance(sparse_paths, list) or any(not isinstance(path, str) for path in sparse_paths):
        raise RuntimeError("marketplaceのsparse_pathsが不正なため元の登録を保持した")
    for path in sparse_paths:
        restore.extend(("--sparse", path))
    return _replace_marketplace(root, name, restore)


def _replace_marketplace(root: Path, name: str, restore: list[str]) -> bool:
    if not _command(["plugin", "marketplace", "remove", name]):
        raise RuntimeError("旧marketplaceの登録を変更できなかった。元の登録を確認する")
    if _command(["plugin", "marketplace", "add", str(root)]):
        return True
    if _command(restore):
        raise RuntimeError("local marketplaceの追加に失敗した。元の登録を復元済み")
    raise RuntimeError(
        f"local marketplaceの追加と元の登録の復元に失敗した。{_codex_home() / 'config.toml'}のmarketplaces.{name}を復旧する"
    )


def _installed(data: dict[str, Any], plugin_id: str) -> tuple[bool, dict[str, Any] | None]:
    installed = data.get("installed")
    if not isinstance(installed, list):
        return False, None
    plugin = None
    for item in installed:
        if not isinstance(item, dict) or not isinstance(item.get("pluginId"), str):
            return False, None
        if item["pluginId"] != plugin_id:
            continue
        if not isinstance(item.get("version"), str) or not isinstance(item.get("enabled"), bool):
            return False, None
        if plugin is None:
            plugin = item
    return True, plugin


def _outcome(
    changed: bool,
    notices: list[post_apply_outcome.PostApplyNotice] | tuple[post_apply_outcome.PostApplyNotice, ...],
    *,
    deferred: bool = False,
) -> post_apply_outcome.PostApplyOutcome:
    return post_apply_outcome.PostApplyOutcome(changed=changed, notices=tuple(dict.fromkeys(notices)), deferred=deferred)


def _append_restart_notice_if_daemon_running(notices: list[post_apply_outcome.PostApplyNotice]) -> None:
    """稼働中のCodex daemonがある場合だけ再起動案内を追加する。"""
    if _command(["app-server", "daemon", "version"]):
        notices.append(_CODEX_PLUGIN_RESTART_NOTICE)


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", CODEX_HOME))


def _append_exception_message(error: BaseException, message: str) -> None:
    current = str(error)
    error.args = (f"{current}\n{message}" if current else message,)


def _verify_expected_state(plugin_id: str, version: str) -> None:
    after = _codex_json(plugin_list_args(_marketplace_of(plugin_id)))
    after_known, installed = _installed(after, plugin_id) if after is not None else (False, None)
    if not after_known or installed is None or installed.get("version") != version or installed.get("enabled") is not True:
        raise RuntimeError("Codex plugin更新後の状態が期待値と一致しない")


def _hook_bin() -> Path:
    return Path.home() / ".local" / "bin"


def _install_hook_wrapper(root: Path) -> bool:
    try:
        plugin_root = codex_plugin_manifests.marketplace_plugin_root(root, "agent-toolkit").resolve()
    except ValueError as error:
        raise RuntimeError(str(error)) from error
    changed = False
    for name in ("atk-hook", "atk-hook.cmd") if os.name == "nt" else ("atk-hook",):
        source = plugin_root / "scripts" / name
        destination = _hook_bin() / name
        data = source.read_bytes()
        if destination.is_file() and destination.read_bytes() == data:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        if name == "atk-hook":
            destination.chmod(0o755)
        changed = True
    if (plugin_root / "agent_toolkit/_hooks/git_commit_msg.py").is_file():
        directory = host_homes.commit_hook_directory(Path.home(), "codex")
        hooks_changed = commit_hook_environment.install(directory, plugin_root)
        config_changed = commit_hook_environment.merge_codex_config(_codex_home() / "config.toml", directory)
        return changed or hooks_changed or config_changed
    return changed


def _saved_cache_root(marketplace_name: str, plugin_name: str) -> Path:
    """CLI更新中に旧versionを退避する場所を返す。

    cacheと同じ`CODEX_HOME`の配下に置き、通常はプラグインのバージョンディレクトリの名前の変更だけで退避・復元する。
    場所を固定し、中断した実行が残した退避は次回の実行が戻す。
    """
    return _codex_home() / ".dotfiles-plugin-cache-saved" / marketplace_name / plugin_name


def _check_cache(new_cache: Path, *, toolkit_plugin: bool) -> None:
    if not toolkit_plugin and not any(path.is_file() for path in (new_cache / "skills").glob("*/SKILL.md")):
        raise RuntimeError("Codex plugin更新後のskills実体を確認できない")
    if toolkit_plugin and not (new_cache / "agent_toolkit" / "hook.py").is_file():
        raise RuntimeError("Codex plugin更新後のhook実体を確認できない")


def _stage_update(root: Path, destination: Path, plugin_id: str, *, toolkit_plugin: bool) -> None:
    """公式CLIが旧版を消す範囲を隔離し、更新中も会話が参照するパスを残す。  pyfltr: allow-comment"""
    plugin, _, marketplace = plugin_id.partition("@")
    with private_directory.temporary(destination.parent, ".codex-update-") as directory:
        for args in (["plugin", "marketplace", "add", str(root)], ["plugin", "add", plugin_id]):
            result = common.run_subprocess(
                [str(_CODEX_EXECUTABLE.get()), *args],
                timeout=_TIMEOUT,
                tag="codex",
                env_overrides={"CODEX_HOME": str(directory)},
            )
            if result is None or result.returncode != 0:
                if result is not None:
                    output = (result.stderr or result.stdout or "出力なし")[-_FAILURE_OUTPUT_LIMIT:]
                    logger.info(log_format.format_status("codex", f"{' '.join(args)}: {output}"), extra=log_format.LOG_ONLY)
                operation = " ".join(args[:-1])
                raise RuntimeError(
                    f"Codex {operation}に失敗。旧版を保持。"
                    f"update-dotfiles logsで、{operation}を含むcodexの行を確認してください。"
                )
        staged = directory / "plugins/cache" / marketplace / plugin / destination.name
        _check_cache(staged, toolkit_plugin=toolkit_plugin)
        staged.rename(destination)


def _install_directly(cache_root: Path, saved_root: Path, version: str, plugin_id: str, *, toolkit_plugin: bool) -> None:
    try:
        codex_plugin_cache.snapshot_plugin_caches(cache_root, saved_root, version)
    except OSError:
        codex_plugin_cache.restore_plugin_caches(cache_root, saved_root, installed_version=None, rollback=False)
        raise
    if not _command(["plugin", "add", plugin_id]):
        try:
            codex_plugin_cache.restore_plugin_caches(cache_root, saved_root, installed_version=None, rollback=True)
        except OSError as error:
            raise RuntimeError(
                f"Codex plugin addと旧cacheの復旧に失敗。退避先を保持: {saved_root}: {error}。"
                f"{_PLUGIN_ADD_DIAGNOSTIC}{_SAVED_CACHE_RETRY}"
            ) from error
        raise RuntimeError(f"Codex plugin addに失敗。{_PLUGIN_ADD_DIAGNOSTIC}")
    try:
        _check_cache(cache_root / version, toolkit_plugin=toolkit_plugin)
    finally:
        try:
            codex_plugin_cache.restore_plugin_caches(cache_root, saved_root, installed_version=version, rollback=False)
        except OSError as error:
            raise RuntimeError(
                f"Codex plugin更新後の旧cache復旧に失敗。退避先を保持: {saved_root}: {error}。{_SAVED_CACHE_RETRY}"
            ) from error


def _sync_local_plugin(
    root: Path,
    marketplace_name: str,
    plugin_name: str,
    version: str,
    current: dict[str, Any] | None,
    notices: list[post_apply_outcome.PostApplyNotice],
) -> tuple[bool, bool]:
    """Local marketplaceのpluginを指定のバージョンへ同期し、変更の有無を返す。"""
    cache_root = _codex_home() / "plugins" / "cache" / marketplace_name / plugin_name
    saved_root = _saved_cache_root(marketplace_name, plugin_name)
    try:
        codex_plugin_cache.restore_plugin_caches(cache_root, saved_root, installed_version=None, rollback=False)
    except OSError as error:
        raise RuntimeError(
            f"前回の実行が退避した旧cacheの復旧に失敗。退避先を保持: {saved_root}: {error}。{_SAVED_CACHE_RETRY}"
        ) from error
    if current is not None and current.get("enabled") is False:
        disabled = plugin_name == "agent-toolkit" and commit_hook_environment.merge_codex_config(
            _codex_home() / "config.toml", None
        )
        return disabled, False

    pruned = codex_plugin_cache.prune_retired_versions(
        cache_root, {version} if current is None else {version, current["version"]}
    )
    plugin_id = f"{plugin_name}@{marketplace_name}"
    needs_plugin_add = current is None or current.get("version") != version
    toolkit_plugin = plugin_name == "agent-toolkit"
    wrapper_changed = _install_hook_wrapper(root) if toolkit_plugin else False
    if needs_plugin_add:
        destination = cache_root / version
        if current is not None and cache_root.is_dir() and not codex_plugin_cache.path_exists(destination):
            _stage_update(root, destination, plugin_id, toolkit_plugin=toolkit_plugin)
        else:
            _install_directly(cache_root, saved_root, version, plugin_id, toolkit_plugin=toolkit_plugin)
        if kept := codex_plugin_cache.retire_shadowing_versions(cache_root, version):
            # 更新前のキャッシュを選ぶ間は信頼の更新も`/hooks`の案内も行わない。  # pyfltr: allow-comment
            notices.append(codex_plugin_cache.shadowing_notice(plugin_id, version, kept))
            if toolkit_plugin:
                _remove_legacy_links(root)
            return True, True
        # 戻す前に照合すると、復元したキャッシュをCodexが選ぶ状態を見逃す。  # pyfltr: allow-comment
        _verify_expected_state(plugin_id, version)
    if toolkit_plugin:
        # 同じバージョンでも、導入済みの実体が配布元と同じ内容なら信頼を更新する。  # pyfltr: allow-comment
        expected_bundle = codex_hook_trust.installed_bundle(
            _plugin_source(root, marketplace_name, plugin_name), cache_root / version
        )
        listing = (
            _hooks_list(registration=(plugin_id, cache_root / version, expected_bundle))
            if expected_bundle is not None
            else _hooks_list()
        )
        if codex_hook_trust.notice_required(listing, plugin_id):
            notices.insert(0, codex_hook_trust.TRUST_NOTICE)
    removed_legacy_links = _remove_legacy_links(root) if toolkit_plugin else False
    return needs_plugin_add or wrapper_changed or removed_legacy_links or pruned, False


def _remove_unused_plugins() -> post_apply_outcome.PostApplyOutcome:
    """Codexで使用しない導入済みpluginを除去する。"""
    changed = False
    deferred = False
    notices: list[post_apply_outcome.PostApplyNotice] = []
    for plugin_id in _UNUSED_PLUGINS:
        installed_data = _codex_json(plugin_list_args(_marketplace_of(plugin_id)))
        if installed_data is None:
            logger.warning(
                log_format.format_status(
                    plugin_id,
                    "plugin一覧の取得に失敗したためスキップ。導入済みpluginを保持して処理は継続します。"
                    "codex plugin list --jsonで原因を確認し、解消後にupdate-dotfilesを再実行してください。",
                )
            )
            continue
        state_known, installed = _installed(installed_data, plugin_id)
        if not state_known:
            logger.warning(
                log_format.format_status(
                    plugin_id,
                    "plugin一覧の構造が不正なためスキップ。導入済みpluginを保持して処理は継続します。"
                    "codex plugin list --jsonの出力とCodexのバージョンを添えてdotfilesの作者へ報告してください。",
                )
            )
            continue
        if installed is None:
            continue
        # removeもキャッシュ整理と同様に実体を回収するため、参照し得るCodexが稼働中なら延期する。
        if running := codex_plugin_cache.codex_sessions_using_plugin():
            running_text = codex_processes.format_running_processes(running)
            logger.warning(
                log_format.format_status(
                    plugin_id,
                    f"Codexが稼働中のため使用しないpluginの除去を延期: {running_text}。導入済みの実体を保持しました。"
                    + codex_plugin_cache.DEFERRED_RETRY,
                )
            )
            notices.append(
                post_apply_outcome.PostApplyNotice(
                    message=(
                        f"Codexが稼働中のため、使用しない{plugin_id}の除去を延期しました（稼働中: {running_text}）。"
                        "利用中のセッションを守るため導入済みの実体を保持しています。" + codex_plugin_cache.DEFERRED_RETRY
                    ),
                )
            )
            deferred = True
            continue
        if not _command(["plugin", "remove", plugin_id]):
            logger.warning(
                log_format.format_status(
                    plugin_id,
                    "plugin除去に失敗したため続行。導入済みの実体は保持した。更新担当はログで失敗理由を確認し、"
                    "原因の解消後にupdate-dotfilesを再実行する。",
                )
            )
            continue
        changed = True
        _append_restart_notice_if_daemon_running(notices)
    return _outcome(changed, notices, deferred=deferred)


def _remove_legacy_links(root: Path) -> bool:
    changed = False
    skills = _codex_home() / "skills"
    if not codex_plugin_cache.path_exists(skills):
        return False
    source_root = (root / "agent-toolkit/skills").resolve()
    for path in skills.iterdir():
        if not common.is_link_like(path):
            continue
        try:
            target = path.resolve(strict=False)
            target.relative_to(source_root)
        except OSError, ValueError:
            continue
        common.remove_link_like(path)
        changed = True
    return changed


def _append_notices_to_exception(error: Exception, notices: list[post_apply_outcome.PostApplyNotice]) -> None:
    unique_notices = tuple(dict.fromkeys(notices))
    if not unique_notices:
        return
    _append_exception_message(error, "post-apply案内:\n" + "\n".join(notice.render() for notice in unique_notices))


def run() -> post_apply_outcome.PostApplyOutcome:
    """marketplaceを登録してagent-toolkitを導入・更新する。

    導入・更新と状態確認の失敗は警告を出力してスキップと数え、配布先ファイルの書き込みの失敗は例外として失敗と数える。
    """
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    external_changed = external_web_guidance.run("codex")
    codex = common.resolve_executable("codex")
    if codex is None:
        logger.info(
            log_format.format_status(
                "codex plugins", "codex CLIが見つからずスキップ。Codexを使わない場合は対応不要です（処理は継続した）。"
            )
        )
        return _outcome(False, [])

    token = _CODEX_EXECUTABLE.set(codex)
    notices: list[post_apply_outcome.PostApplyNotice] = []
    try:
        unused_outcome = _remove_unused_plugins()
        changed = unused_outcome.changed or external_changed
        notices.extend(unused_outcome.notices)
        unused_deferred = unused_outcome.deferred
        root = common.find_dotfiles_root()
        if root is None:
            return _outcome(changed, notices, deferred=unused_deferred)
        root = codex_plugin_manifests.local_marketplace(root)
        targets = tuple(_target(root, name) for name in _MANAGED_PLUGINS)
        if any(target is None for target in targets):
            logger.warning(
                log_format.format_status(
                    "codex plugins",
                    "Codex plugin manifestが不正なためスキップ。update-dotfilesを再実行し、解消しない場合は"
                    f"{root / '.agents/plugins/marketplace.json'}と同ファイルのsourceが指すplugin.jsonの内容を"
                    "dotfilesの作者へ報告してください。",
                )
            )
            return _outcome(changed, notices, deferred=unused_deferred)
        resolved_targets = tuple(target for target in targets if target is not None)
        marketplace_name = resolved_targets[0][0]
        if marketplace_name.endswith(codex_plugin_manifests.DEVELOPMENT_MARKETPLACE_SUFFIX):
            logger.warning(
                log_format.format_status(
                    "codex plugins",
                    "正規のローカル配布物がないため、開発用marketplaceからの導入を中止。"
                    "update-dotfilesを再実行して正規の配布物を生成してください。",
                )
            )
            return _outcome(changed, notices, deferred=unused_deferred)
        if any(_plugin_source(root, name, plugin) is None for name, plugin, _version in resolved_targets):
            logger.warning(
                log_format.format_status(
                    "codex plugins",
                    f"Codex pluginのlocal sourceが不正なためスキップ。{root / '.agents/plugins/marketplace.json'}の"
                    "sourceが作業ツリー内の実在するディレクトリを指すか確認し、update-dotfilesを再実行してください。",
                )
            )
            return _outcome(changed, notices, deferred=unused_deferred)
        marketplace_data = _codex_json(["plugin", "marketplace", "list", "--json"])
        if marketplace_data is None:
            return _outcome(changed, notices, deferred=unused_deferred)
        registered_root = _marketplace_root(marketplace_data, marketplace_name)
        if registered_root is None:
            if not _command(["plugin", "marketplace", "add", str(root)]):
                return _outcome(changed, notices, deferred=unused_deferred)
            changed = True
        elif registered_root != root.resolve():
            if _migrate_cached_marketplace(root, marketplace_name, registered_root):
                changed = True
            else:
                logger.error(
                    log_format.format_status(
                        "codex plugins",
                        f"marketplace登録先が異なるため、現在の登録を保持した: {registered_root}。"
                        "更新担当は、ユーザーがこの作業ツリーへの変更を選んだ場合に限り、"
                        f'codex plugin marketplace remove "{marketplace_name}"を実行し、'
                        f'codex plugin marketplace add "{root}"で登録してupdate-dotfilesを再実行する。',
                    )
                )
                return _outcome(changed, notices, deferred=unused_deferred)

        before = _codex_json(plugin_list_args(marketplace_name))
        if before is None:
            logger.error(
                log_format.format_status(
                    "codex plugins",
                    "更新前のplugin状態を取得できないため中止。codex plugin list --jsonで状態を確認し、"
                    "取得できる状態にしてからupdate-dotfilesを再実行してください。",
                )
            )
            return _outcome(changed, notices, deferred=unused_deferred)
        if not all(_installed(before, f"{plugin}@{marketplace_name}")[0] for _name, plugin, _version in resolved_targets):
            logger.error(
                log_format.format_status(
                    "codex plugins",
                    "更新前のplugin状態を取得できないため中止。codex plugin list --jsonで状態を確認し、"
                    "取得できる状態にしてからupdate-dotfilesを再実行してください。",
                )
            )
            return _outcome(changed, notices, deferred=unused_deferred)
        local_changed = False
        plugin_updated = False
        deferred = False
        for _name, plugin_name, version in resolved_targets:
            _known, current = _installed(before, f"{plugin_name}@{marketplace_name}")
            plugin_changed, plugin_deferred = _sync_local_plugin(root, marketplace_name, plugin_name, version, current, notices)
            plugin_updated = plugin_updated or (plugin_changed and (current is None or current.get("version") != version))
            local_changed = local_changed or plugin_changed
            deferred = deferred or plugin_deferred
        if plugin_updated:
            _append_restart_notice_if_daemon_running(notices)
        return _outcome(changed or local_changed, notices, deferred=deferred or unused_deferred)
    except RuntimeError as error:
        # 導入・更新とその後の状態確認の失敗。設定ファイルとランチャーの書き込みの失敗（OSError）は失敗として送出する。
        logger.warning(
            log_format.format_status(
                "codex plugins",
                f"導入または更新に失敗: {error}。codex plugin list --jsonで状態を確認し、"
                "表示された原因を解消してからupdate-dotfilesを再実行してください。",
            )
        )
        return _outcome(False, notices)
    except Exception as error:
        _append_notices_to_exception(error, notices)
        raise
    finally:
        _CODEX_EXECUTABLE.reset(token)
