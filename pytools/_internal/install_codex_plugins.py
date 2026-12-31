import contextvars
import dataclasses
import itertools
import json
import logging
import os
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import psutil
from agent_toolkit._common import (
    commit_hook_environment,
    dotfiles_mode,
    host_homes,
    plugin_manifest,
    private_directory,
    process_tree,
)

from pytools._internal import (
    codex_hook_trust,
    codex_plugin_cache,
    codex_plugin_manifests,
    codex_processes,
    codex_runtime,
    common,
    external_web_guidance,
    log_format,
    post_apply_outcome,
)

logger = logging.getLogger(__name__)
# ウォームアップの承認先は環境変数にかかわらず既定のホームに限る。 pyfltr: allow-comment(判断の理由)
CODEX_HOME = Path.home() / ".codex"
_TIMEOUT = 60.0
_FAILURE_OUTPUT_LIMIT = 2000
_SAVED_CACHE_RETRY = (
    "次回のupdate-dotfilesが退避先から戻します。解消しない場合は退避先を変更せず、"
    "表示された内容とパスをdotfilesの作者へ報告してください。"
)

_PLUGIN_ADD_DIAGNOSTIC = "原因はupdate-dotfiles logsで、`plugin add`を含む`codex`の行を確認してください。"

_CODEX_EXECUTABLE: contextvars.ContextVar[Path] = contextvars.ContextVar("codex_executable", default=Path("codex"))

_UNUSED_PLUGINS: tuple[str, ...] = ("compact-plus@compact-plus",)
_ACCOUNT_PLUGIN_RECORD = ".codex-remote-plugin-install.json"
_MANAGED_PLUGINS: tuple[str, ...] = ("agent-basics", "agent-toolkit")


def _operation(args: list[str]) -> str:
    return " ".join(["codex", *itertools.takewhile(lambda arg: not arg.startswith("-"), args[:3])])


def _run(args: list[str]) -> subprocess.CompletedProcess[str] | None:
    with log_format.timed(logger, _operation(args)):
        result = common.run_subprocess([str(_CODEX_EXECUTABLE.get()), *args], timeout=_TIMEOUT, tag="codex")
    if result is not None and result.returncode != 0:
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
    """マーケットプレイスを指定しない`codex plugin list`はリモートカタログ（chatgpt.com）へ接続して応答を待つ。
    codex-cli 0.165.0では、応答しないプロキシ経由で約30秒かかり、`--marketplace`を付けると接続せず0.1秒で終わった。
    pyfltr: allow-comment(外部制約)
    """
    return ["plugin", "list", "--json", "--marketplace", marketplace]


def _command(args: list[str]) -> bool:
    result = _run(args)
    return result is not None and result.returncode == 0


@log_format.timed(logger, "Codexのフックの確認")
def _hooks_list(*, registration: tuple[str, Path, str] | None = None) -> dict[str, Any] | None:
    known: list[psutil.Process] = []
    listing = None
    try:
        with (
            process_tree.ProcessIdentityPins() as pins,
            process_tree.process_scope(
                [str(_CODEX_EXECUTABLE.get()), "app-server", "--stdio"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                close_streams=False,
                known=known,
                pins=pins,
            ) as process,
        ):
            listing = codex_hook_trust.query_hooks(process, timeout=_TIMEOUT, known=known, pins=pins, registration=registration)
    except (OSError, codex_hook_trust.HookQueryError) as error:
        logger.warning(
            "codex app-server --stdio: フックの信頼状態の確認に失敗: %s",
            error,
            extra={**log_format.LOG_ONLY, "post_apply_manual_action": True},
        )
        return None
    except process_tree.ReclaimError as error:
        if listing is None or not error.only_waits_in_kernel():
            raise
    return listing


def _local_source(root: Path, plugin_name: str) -> tuple[str, Path] | None:
    try:
        marketplace = json.loads((root / ".agents/plugins/marketplace.json").read_text(encoding="utf-8"))
        entry = next(item for item in marketplace["plugins"] if isinstance(item, dict) and item.get("name") == plugin_name)
        name, source = marketplace["name"], entry["source"]
        if not isinstance(name, str) or source["source"] != "local" or not isinstance(source["path"], str):
            return None
        path = (root / source["path"]).resolve()
        return (name, path) if path.is_relative_to(root.resolve()) else None
    except OSError, ValueError, KeyError, StopIteration, TypeError:
        return None


def _target(root: Path, plugin_name: str = "agent-toolkit") -> tuple[str, str, str] | None:
    local = _local_source(root, plugin_name)
    if local is None:
        return None
    marketplace_name, source = local
    try:
        plugin = plugin_manifest.load(source, relative=Path(".codex-plugin/plugin.json"))
        if plugin is None or plugin["name"] != plugin_name:
            return None
        version = plugin["version"]
    except OSError, ValueError, KeyError, TypeError:
        return None
    if not isinstance(version, str) or not codex_plugin_cache.valid_version_name(version):
        return None
    return marketplace_name, plugin_name, version


def _marketplace_root(data: dict[str, Any], name: str) -> Path | None:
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
    if root.name == codex_plugin_manifests.LOCAL_MARKETPLACE and registered_root == root.parent.resolve():
        restore = ["plugin", "marketplace", "add", str(registered_root)]
        return _replace_marketplace(root, name, restore)
    if not registered_root.is_relative_to((codex_runtime.codex_home() / ".tmp" / "marketplaces").resolve()):
        return False
    source = common.read_settings_text(codex_runtime.codex_home() / "config.toml")
    if source is None:
        return False
    config = tomllib.loads(source.removeprefix("\ufeff"))
    original = config.get("marketplaces", {}).get(name)
    if not isinstance(original, dict) or original.get("source_type") != "git" or not isinstance(original.get("source"), str):
        return False
    if set(original) - {"source_type", "source", "ref", "sparse_paths"}:
        raise RuntimeError("マーケットプレイス登録に未対応の設定があるため、元の登録を保持した")
    restore = ["plugin", "marketplace", "add", original["source"]]
    if reference := original.get("ref"):
        if not isinstance(reference, str):
            raise RuntimeError("マーケットプレイスのrefが文字列ではないため元の登録を保持した")
        restore.extend(("--ref", reference))
    sparse_paths = original.get("sparse_paths", [])
    if not isinstance(sparse_paths, list) or any(not isinstance(path, str) for path in sparse_paths):
        raise RuntimeError("マーケットプレイスのsparse_pathsが不正なため元の登録を保持した")
    for path in sparse_paths:
        restore.extend(("--sparse", path))
    return _replace_marketplace(root, name, restore)


def _replace_marketplace(root: Path, name: str, restore: list[str]) -> bool:
    if not _command(["plugin", "marketplace", "remove", name]):
        raise RuntimeError("旧マーケットプレイスの登録を変更できなかった。元の登録を確認する")
    if _command(["plugin", "marketplace", "add", str(root)]):
        return True
    if _command(restore):
        raise RuntimeError("ローカルのマーケットプレイスの追加に失敗した。元の登録を復元済み")
    raise RuntimeError(
        "ローカルのマーケットプレイスの追加と元の登録の復元に失敗した。"
        f"{codex_runtime.codex_home() / 'config.toml'}のmarketplaces.{name}を復旧する"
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
) -> post_apply_outcome.PostApplyOutcome:
    return post_apply_outcome.PostApplyOutcome(changed=changed, notices=tuple(dict.fromkeys(notices)))


def _append_exception_message(error: BaseException, message: str) -> None:
    current = str(error)
    error.args = (f"{current}\n{message}" if current else message,)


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
        mode = 0o755 if name == "atk-hook" else None
        if not common.atomic_write_bytes(destination, data, mode=mode, tag="codex plugins"):
            raise OSError(f"フックの配置に失敗: {destination}")
        changed = True
    if (plugin_root / "agent_toolkit/_hooks/git_commit_msg.py").is_file():
        directory = host_homes.commit_hook_directory(Path.home(), "codex")
        hooks_changed = commit_hook_environment.install(directory, plugin_root)
        config_changed = commit_hook_environment.merge_codex_config(codex_runtime.codex_home() / "config.toml", directory)
        return changed or hooks_changed or config_changed
    return changed


def _saved_cache_root(marketplace_name: str, plugin_name: str) -> Path:
    return codex_runtime.codex_home() / ".dotfiles-plugin-cache-saved" / marketplace_name / plugin_name


def _check_cache(new_cache: Path, *, toolkit_plugin: bool) -> None:
    if not toolkit_plugin and not any(path.is_file() for path in (new_cache / "skills").glob("*/SKILL.md")):
        raise RuntimeError("Codexプラグイン更新後のスキル実体を確認できない")
    if toolkit_plugin and not (new_cache / "agent_toolkit" / "hook.py").is_file():
        raise RuntimeError("Codexプラグイン更新後のフック実体を確認できない")


def _stage_update(root: Path, destination: Path, plugin_id: str, *, toolkit_plugin: bool) -> None:
    plugin, _, marketplace = plugin_id.partition("@")
    with private_directory.temporary(destination.parent, ".codex-update-") as directory:
        for args in (["plugin", "marketplace", "add", str(root)], ["plugin", "add", plugin_id]):
            with log_format.timed(logger, f"{_operation(args)}（新しいバージョンの準備）"):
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
                    f"`codex {operation}`に失敗。旧バージョンを保持。"
                    f"update-dotfiles logsで、{operation}を含むcodexの行を確認してください。"
                )
        staged = directory / "plugins/cache" / marketplace / plugin / destination.name
        _check_cache(staged, toolkit_plugin=toolkit_plugin)
        staged.rename(destination)


@dataclasses.dataclass
class _SyncProgress:
    changed: bool
    notices: list[post_apply_outcome.PostApplyNotice] = dataclasses.field(default_factory=list)
    expected: dict[str, str] = dataclasses.field(default_factory=dict)
    toolkit: tuple[str, Path] | None = None

    def outcome(self) -> post_apply_outcome.PostApplyOutcome:
        return _outcome(self.changed, self.notices)


def _install_directly(
    progress: _SyncProgress, cache_root: Path, saved_root: Path, version: str, plugin_id: str, *, toolkit_plugin: bool
) -> None:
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
                f"Codex plugin addと旧キャッシュの復旧に失敗。退避先を保持: {saved_root}: {error}。"
                f"{_PLUGIN_ADD_DIAGNOSTIC}{_SAVED_CACHE_RETRY}"
            ) from error
        raise RuntimeError(f"Codex plugin addに失敗。{_PLUGIN_ADD_DIAGNOSTIC}")
    progress.changed = True
    try:
        _check_cache(cache_root / version, toolkit_plugin=toolkit_plugin)
    finally:
        try:
            codex_plugin_cache.restore_plugin_caches(cache_root, saved_root, installed_version=version, rollback=False)
        except OSError as error:
            raise RuntimeError(
                f"Codexプラグイン更新後の旧キャッシュ復旧に失敗。退避先を保持: {saved_root}: {error}。{_SAVED_CACHE_RETRY}"
            ) from error


def _sync_local_plugin(
    root: Path,
    marketplace_name: str,
    plugin_name: str,
    version: str,
    current: dict[str, Any] | None,
    progress: _SyncProgress,
) -> None:
    cache_root = codex_runtime.codex_home() / "plugins" / "cache" / marketplace_name / plugin_name
    saved_root = _saved_cache_root(marketplace_name, plugin_name)
    if current is not None and current.get("enabled") is False:
        progress.changed |= plugin_name == "agent-toolkit" and commit_hook_environment.merge_codex_config(
            codex_runtime.codex_home() / "config.toml", None
        )
        return

    plugin_id = f"{plugin_name}@{marketplace_name}"
    needs_plugin_add = current is None or current.get("version") != version
    toolkit_plugin = plugin_name == "agent-toolkit"
    if toolkit_plugin:
        progress.changed |= _install_hook_wrapper(root)
    if needs_plugin_add:
        destination = cache_root / version
        if current is not None and cache_root.is_dir() and not codex_plugin_cache.path_exists(destination):
            _stage_update(root, destination, plugin_id, toolkit_plugin=toolkit_plugin)
            progress.changed = True
        else:
            _install_directly(progress, cache_root, saved_root, version, plugin_id, toolkit_plugin=toolkit_plugin)
        with log_format.timed(logger, f"{plugin_name}の新しいバージョンの先読み"):
            codex_plugin_cache.stamp_installed(destination)
        progress.expected[plugin_id] = version
    if toolkit_plugin:
        progress.toolkit = plugin_id, cache_root / version


def _disable_account_copies(names: list[str]) -> bool:
    """Codex 0.180.0は、アカウントに登録されたプラグインを起動のたびに同期し、同名の導入済みプラグインと並べて読み込む。
    同期の対象なので実体を消しても止まらず、アカウントから外すとほかの端末やChatGPTにも及ぶため、この端末の設定で無効にする。
    ユーザーが設定した有効・無効は変えない。 pyfltr: allow-comment(外部制約)
    """
    home = codex_runtime.codex_home()
    copies = [
        f"{name}@{record.parent.parent.name}"
        for name in names
        for record in sorted((home / "plugins/cache").glob(f"*/{name}/{_ACCOUNT_PLUGIN_RECORD}"))
    ]
    if not copies:
        return False

    def disable(document: Any) -> None:
        plugins = document.setdefault("plugins", {})
        for plugin_id in copies:
            if plugin_id not in plugins:
                plugins[plugin_id] = {"enabled": False}

    if not commit_hook_environment.edit_codex_config(home / "config.toml", disable):
        return False
    logger.info(
        log_format.format_status(
            "codex plugins", f"導入済みのプラグインと重複する、アカウント側の写しをこの端末で無効にした: {'、'.join(copies)}"
        )
    )
    return True


def _verify_updates(root: Path, marketplace_name: str, progress: _SyncProgress) -> None:
    if progress.expected:
        after = _codex_json(plugin_list_args(marketplace_name))
        for plugin_id, version in progress.expected.items():
            known, installed = _installed(after, plugin_id) if after is not None else (False, None)
            if not known or installed is None or installed["version"] != version or not installed["enabled"]:
                raise RuntimeError("Codexプラグイン更新後の状態が期待値と一致しない")
    if progress.toolkit:
        plugin_id, destination = progress.toolkit
        local = _local_source(root, "agent-toolkit")
        expected_bundle = codex_hook_trust.installed_bundle(None if local is None else local[1], destination)
        listing = (
            _hooks_list(registration=(plugin_id, destination, expected_bundle))
            if expected_bundle is not None
            else _hooks_list()
        )
        if listing is None:
            progress.notices.insert(0, codex_hook_trust.UNKNOWN_TRUST_NOTICE)
        elif codex_hook_trust.notice_required(listing, plugin_id):
            progress.notices.insert(0, codex_hook_trust.TRUST_NOTICE)
        progress.changed |= _remove_legacy_links(root)


def _remove_unused_plugins() -> post_apply_outcome.PostApplyOutcome:
    changed = False
    notices: list[post_apply_outcome.PostApplyNotice] = []
    for plugin_id in _UNUSED_PLUGINS:
        home = codex_runtime.codex_home()
        plugin, _, marketplace = plugin_id.rpartition("@")
        if not codex_plugin_cache.path_exists(home / "plugins/cache" / marketplace / plugin):
            try:
                source = common.read_settings_text(home / "config.toml")
                if not source or plugin_id not in tomllib.loads(source.removeprefix("\ufeff")).get("plugins", {}):
                    continue
            except OSError, ValueError, TypeError:
                pass
        installed_data = _codex_json(plugin_list_args(marketplace))
        if installed_data is None:
            logger.warning(
                log_format.format_status(
                    plugin_id,
                    "プラグイン一覧の取得に失敗したためスキップ。導入済みプラグインを保持して処理は継続します。"
                    "codex plugin list --jsonで原因を確認し、解消後にupdate-dotfilesを再実行してください。",
                )
            )
            continue
        state_known, installed = _installed(installed_data, plugin_id)
        if not state_known:
            logger.warning(
                log_format.format_status(
                    plugin_id,
                    "プラグイン一覧の構造が不正なためスキップ。導入済みプラグインを保持して処理は継続します。"
                    "codex plugin list --jsonの出力とCodexのバージョンを添えてdotfilesの作者へ報告してください。",
                )
            )
            continue
        if installed is None:
            continue
        if running := codex_plugin_cache.codex_sessions_using_plugin():
            running_text = codex_processes.format_running_processes(running)
            logger.warning(
                log_format.format_status(
                    plugin_id,
                    f"Codexが稼働中のため使用しないプラグインの除去を延期: {running_text}。導入済みの実体を保持しました。"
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
            continue
        if not _command(["plugin", "remove", plugin_id]):
            logger.warning(
                log_format.format_status(
                    plugin_id,
                    "プラグイン除去に失敗したため続行。導入済みの実体は保持した。更新担当はログで失敗理由を確認し、"
                    "原因の解消後にupdate-dotfilesを再実行する。",
                )
            )
            continue
        changed = True
    return _outcome(changed, notices)


def _remove_legacy_links(root: Path) -> bool:
    changed = False
    skills = codex_runtime.codex_home() / "skills"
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
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    with log_format.timed(logger, "Web品質ガイドの同期"):
        changed = external_web_guidance.run("codex")
    codex = codex_runtime.find_runtime_launcher()
    if codex is None:
        logger.info(
            log_format.format_status(
                "codex plugins", "codex CLIが見つからずスキップ。Codexを使わない場合は対応不要です（処理は継続した）。"
            )
        )
        return _outcome(changed, [])

    token = _CODEX_EXECUTABLE.set(codex)
    progress = _SyncProgress(changed)
    try:
        unused_outcome = _remove_unused_plugins()
        progress.changed |= unused_outcome.changed
        progress.notices.extend(unused_outcome.notices)
        root = common.find_dotfiles_root()
        if root is None:
            return progress.outcome()
        root = codex_plugin_manifests.local_marketplace(root)
        targets = tuple(_target(root, name) for name in _MANAGED_PLUGINS)
        if any(target is None for target in targets):
            raise RuntimeError(
                "Codexプラグインマニフェストが不正。update-dotfilesを再実行しても解消しない場合は"
                f"{root / '.agents/plugins/marketplace.json'}と同ファイルのsourceが指すplugin.jsonの内容を"
                "dotfilesの作者へ報告してください"
            )
        resolved_targets = tuple(target for target in targets if target is not None)
        marketplace_name = resolved_targets[0][0]
        if marketplace_name.endswith(codex_plugin_manifests.DEVELOPMENT_MARKETPLACE_SUFFIX):
            raise RuntimeError(
                "正規のローカル配布物がないため、開発用マーケットプレイスからの導入を中止した。"
                "update-dotfilesを再実行して正規の配布物を生成してください"
            )
        marketplace_data = _codex_json(["plugin", "marketplace", "list", "--json"])
        if marketplace_data is None:
            raise RuntimeError(
                "マーケットプレイスの一覧を取得できないため、プラグインを更新せずに導入済みのバージョンを保持した。"
                "codex plugin marketplace list --jsonで原因を確認してください"
            )
        registered_root = _marketplace_root(marketplace_data, marketplace_name)
        if registered_root is None:
            if not _command(["plugin", "marketplace", "add", str(root)]):
                raise RuntimeError(
                    "マーケットプレイスを登録できないため、プラグインを更新せずに導入済みのバージョンを保持した。"
                    f'codex plugin marketplace add "{root}"で原因を確認してください'
                )
            progress.changed = True
        elif registered_root != root.resolve():
            if not _migrate_cached_marketplace(root, marketplace_name, registered_root):
                raise RuntimeError(
                    f"マーケットプレイス登録先が異なるため、現在の登録を保持した: {registered_root}。"
                    "更新担当は、ユーザーがこの作業ツリーへの変更を選んだ場合に限り、"
                    f'codex plugin marketplace remove "{marketplace_name}"を実行し、'
                    f'codex plugin marketplace add "{root}"で登録してupdate-dotfilesを再実行する'
                )
            progress.changed = True

        before = _codex_json(plugin_list_args(marketplace_name))
        states = {}
        for _, plugin, _version in resolved_targets:
            known, current = _installed(before, f"{plugin}@{marketplace_name}") if before is not None else (False, None)
            if not known:
                raise RuntimeError("更新前のプラグイン状態を取得できないため中止した")
            states[plugin] = current
        retired: list[tuple[Path, float]] = []
        for _name, plugin_name, version in resolved_targets:
            cache_root = codex_runtime.codex_home() / "plugins/cache" / marketplace_name / plugin_name
            saved_root = _saved_cache_root(marketplace_name, plugin_name)
            try:
                codex_plugin_cache.restore_plugin_caches(cache_root, saved_root, installed_version=None, rollback=False)
            except OSError as error:
                raise RuntimeError(
                    f"前回の実行が退避した旧キャッシュの復旧に失敗。退避先を保持: {saved_root}: {error}。{_SAVED_CACHE_RETRY}"
                ) from error
            current = states[plugin_name]
            if current is None or current["enabled"]:
                keep = {version} if current is None else {version, current["version"]}
                retired.extend(codex_plugin_cache.retired_versions(cache_root, keep))
        for _name, plugin_name, version in resolved_targets:
            _sync_local_plugin(root, marketplace_name, plugin_name, version, states[plugin_name], progress)
        progress.changed |= _disable_account_copies(
            [plugin for plugin, state in states.items() if state is None or state["enabled"]]
        )
        with log_format.timed(logger, "Codexプラグインの旧バージョンの片付け"):
            parent = codex_runtime.codex_home() / "plugins/cache" / marketplace_name
            updated = {parent / key.partition("@")[0]: version for key, version in progress.expected.items()}
            removed, kept = codex_plugin_cache.prune_retired_versions(retired, updated)
            progress.changed |= removed
            for cache, names in kept.items():
                plugin_id = f"{cache.name}@{marketplace_name}"
                version = progress.expected.pop(plugin_id)
                progress.notices.append(codex_plugin_cache.shadowing_notice(plugin_id, version, names))
                if cache.name == "agent-toolkit":
                    progress.toolkit = None
                    _remove_legacy_links(root)
        _verify_updates(root, marketplace_name, progress)
        return progress.outcome()
    except RuntimeError as error:
        return dataclasses.replace(
            progress.outcome(),
            failure=f"Codexプラグインの導入または更新に失敗: {error}",
            next_action="codex plugin list --jsonで状態を確認し、表示された原因を解消してからupdate-dotfilesを再実行してください。",
        )
    except Exception as error:
        _append_notices_to_exception(error, progress.notices)
        raise
    finally:
        _CODEX_EXECUTABLE.reset(token)
