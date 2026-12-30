"""Claude Codeは`plugin install`と`plugin update`で`<cache>/<marketplace>/<name>/<version>/`を新設するだけで、更新前のキ
ャッシュを削除しない。
導入時刻には各キャッシュの`.claude-plugin/plugin.json`のmtimeを用いる。
ディレクトリ自体のmtimeは`uv run`が`.venv`などを作成するたびに更新され、導入時刻を表さないためである。
`directory`型のマーケットプレイスのプラグインは、Claude Codeが配布元のフォルダーから読むため、キャッシュを全て消す。
ただし、更新をまたいで残る旧バージョンの`agents_server`と担当は、登録中のキャッシュを複製元にし、Claude Codeの
プロセスにもキャッシュのパスにも現れない。そのため、最初に見てから`_UNREAD_KEEP_SECONDS`が過ぎるまで残す。
pyfltr: allow-comment(外部制約)
"""

import contextlib
import logging
import time
import uuid
from pathlib import Path

import filelock

from pytools._internal import (
    claude_common,
    claude_marketplace,
    claude_plugin_references,
    common,
    log_format,
    plugin_cache_versions,
    post_apply_outcome,
)

logger = logging.getLogger(__name__)

_TAG = "plugin cache"
_MARKETPLACE = "ak110-dotfiles"
_WRITE_ATTEMPTS = 3
_UNREAD_KEEP_SECONDS = 7 * 86400


def run() -> post_apply_outcome.PostApplyOutcome:
    unregistered = _unregister_vanished_projects()
    current_paths = _current_install_paths()
    if current_paths is None:
        return post_apply_outcome.PostApplyOutcome(changed=unregistered)
    cache_root = claude_common.installed_plugins_path().parent / "cache"
    try:
        cache_resolved = cache_root.resolve()
    except OSError as error:
        logger.warning(
            log_format.format_status(
                _TAG,
                f"キャッシュディレクトリを解決できないためスキップ: {error}。"
                f"キャッシュの整理を見送り、処理は継続します。{cache_root}のアクセス権を確認してupdate-dotfilesを再実行してください。",
            )
        )
        return post_apply_outcome.PostApplyOutcome(changed=unregistered)
    lock = filelock.FileLock(cache_resolved / ".dotfiles-removing.lock", timeout=0, preserve_lock_file=True)
    try:
        lock.acquire()
    except filelock.Timeout:
        return post_apply_outcome.PostApplyOutcome(changed=unregistered)
    try:
        return _prune(cache_root, cache_resolved, current_paths, unregistered)
    finally:
        lock.release()


def _prune(
    cache_root: Path, cache_resolved: Path, current_paths: dict[tuple[str, str], set[Path]], unregistered: bool
) -> post_apply_outcome.PostApplyOutcome:
    removing_root = cache_resolved.parent / "dotfiles-removing"
    for leftover in removing_root.glob("*"):
        plugin_cache_versions.remove_detached(leftover)

    unread = _MARKETPLACE if claude_marketplace.is_directory_type_registered() else None
    removed = 0
    held = 0
    failures: list[str] = []
    for marketplace, name in sorted(current_paths):
        plugin_dir = cache_root / marketplace / name
        if any(common.is_link_like(directory) for directory in (plugin_dir, plugin_dir.parent)):
            continue
        try:
            plugin_dir = plugin_dir.resolve()
        except OSError as error:
            logger.warning(
                log_format.format_status(
                    _TAG,
                    f"{plugin_dir} を解決できないため保持: {error}。アクセス権を確認し、update-dotfilesを再実行してください。",
                )
            )
            continue
        if cache_resolved not in plugin_dir.parents or not plugin_dir.is_dir():
            continue
        with claude_plugin_references.cache_lock(plugin_dir):
            try:
                refreshed = _current_install_paths()
                if refreshed is None:
                    continue
                installed = {
                    current
                    for path in refreshed.get((marketplace, name), ())
                    if common.safe_resolve(path.parent) == plugin_dir
                    and (current := common.safe_resolve(path)).parent == plugin_dir
                }
                if marketplace == unread:
                    retired = _version_directories(plugin_dir)
                elif not installed:
                    continue
                else:
                    for current in installed:
                        claude_plugin_references.mark_current(current)
                    registered_under_any_name = {common.safe_resolve(path) for paths in refreshed.values() for path in paths}
                    retired = [
                        path
                        for path, _successor_at in plugin_cache_versions.retired(
                            _version_directories(plugin_dir), installed, ".claude-plugin/plugin.json"
                        )
                        if path not in registered_under_any_name
                    ]
            except OSError as error:
                failures.append(f"登録済み導入先の保持者記録を失効できないため {marketplace}/{name} を保持: {error}")
                continue
            processes = claude_plugin_references.scan() if retired else ()
            for version_dir in retired:
                reasons = claude_plugin_references.holding_reasons(processes, version_dir)
                if reasons:
                    held += 1
                    logger.info(
                        log_format.format_status(
                            log_format.home_short(version_dir),
                            f"稼働中の参照があるため回収候補を保持: {'、'.join(reasons)}。"
                            "参照の終了後に実行するupdate-dotfilesで削除するため、対応不要です（処理は継続した）。",
                        ),
                        extra=log_format.LOG_ONLY,
                    )
                    continue
                if (
                    marketplace == unread
                    and time.time() - claude_plugin_references.first_retired_at(version_dir) < _UNREAD_KEEP_SECONDS
                ):
                    continue
                if cache_resolved not in common.safe_resolve(version_dir).parents:
                    continue
                # 長い名前へ移すと、Windowsのパスの長さの上限を超えて消せないファイルが出る。 pyfltr: allow-comment(外部制約)
                if plugin_cache_versions.remove_version(version_dir, removing_root / uuid.uuid4().hex[:8]):
                    removed += 1
                else:
                    held += 1
            if marketplace == unread:
                with contextlib.suppress(OSError):
                    plugin_dir.rmdir()
    with contextlib.suppress(OSError):
        removing_root.rmdir()
    if held:
        logger.info("プラグインキャッシュ: 参照中のキャッシュ %d 件を保持。参照終了後の通常更新で自動整理します。", held)
    return post_apply_outcome.PostApplyOutcome(
        changed=unregistered or removed > 0,
        failure=" / ".join(failures) or None,
        next_action=(
            "表示されたキャッシュを参照するClaude Codeセッションを終了し、"
            "書込権限を確認してupdate-dotfilesを再実行してください。"
            if failures
            else None
        ),
    )


def _unregister_vanished_projects() -> bool:
    """作業ツリーを消した後は、その場所で`claude plugin uninstall --scope project`を実行できないため、一覧を直接直
    す。 pyfltr: allow-comment(外部制約)
    """
    for _ in range(_WRITE_ATTEMPTS):
        try:
            source, data = common.read_settings(claude_common.installed_plugins_path())
        except OSError, ValueError:
            return False
        plugins = data.get("plugins")
        if not isinstance(plugins, dict):
            return False
        kept: dict[str, object] = {}
        removed = 0
        for key, entries in plugins.items():
            if not key.endswith(f"@{_MARKETPLACE}") or not isinstance(entries, list):
                kept[key] = entries
                continue
            remaining = [entry for entry in entries if not _belongs_to_vanished_project(entry)]
            removed += len(entries) - len(remaining)
            if remaining or not entries:
                kept[key] = remaining
        if not removed:
            return False
        if common.write_settings_hybrid(claude_common.installed_plugins_path(), data, data | {"plugins": kept}, source=source):
            logger.info(log_format.format_status(_TAG, f"存在しない作業ツリーのプラグインの登録 {removed} 件を削除"))
            return True
    logger.info(
        log_format.format_status(
            _TAG,
            f"{log_format.home_short(claude_common.installed_plugins_path())} を更新できないため、存在しない作業ツリーの登録を保持。"
            "次回のupdate-dotfilesが再び削除するため、対応不要です（処理は継続した）。",
        ),
        extra=log_format.LOG_ONLY,
    )
    return False


def _belongs_to_vanished_project(entry: object) -> bool:
    if not isinstance(entry, dict) or entry.get("scope") not in ("project", "local"):
        return False
    value = entry.get("projectPath")
    if not isinstance(value, str) or not (project := Path(value)).is_absolute():
        return False
    try:
        project.stat()
    except FileNotFoundError, NotADirectoryError:
        # Windowsは、接続していないドライブの中のパスにも「見つからない」を返す。 pyfltr: allow-comment(外部制約)
        return Path(project.anchor).is_dir()
    except OSError, ValueError:
        return False
    return False


def _current_install_paths() -> dict[tuple[str, str], set[Path]] | None:
    missing: dict[str, object] = {}
    data = common.load_json_dict(claude_common.installed_plugins_path(), missing, tag=_TAG)
    if data is None or data is missing:
        return None
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        logger.warning(
            log_format.format_status(
                _TAG,
                "プラグイン一覧の構造が想定と異なるためキャッシュの整理を見送り、処理は継続します。"
                f"{claude_common.installed_plugins_path()}の内容とClaude Codeのバージョンを添えてdotfilesの作者へ報告してください。",
            )
        )
        return None
    result: dict[tuple[str, str], set[Path]] = {}
    for key, entries in plugins.items():
        if not isinstance(key, str) or "@" not in key or not isinstance(entries, list):
            continue
        name, marketplace = key.rsplit("@", 1)
        if (
            not name
            or not marketplace
            or any(part in ("", ".", "..") or "/" in part or "\\" in part for part in (name, marketplace))
        ):
            continue
        paths = result.setdefault((marketplace, name), set())
        for entry in entries:
            install_path = entry.get("installPath") if isinstance(entry, dict) else None
            if isinstance(install_path, str) and install_path:
                paths.add(Path(install_path).expanduser())
    return result


def _version_directories(plugin_dir: Path) -> list[Path]:
    try:
        return [child for child in plugin_dir.iterdir() if not common.is_link_like(child) and child.is_dir()]
    except FileNotFoundError:
        return []
