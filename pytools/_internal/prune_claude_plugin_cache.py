"""Claude Codeの登録済み導入先以外から、参照が終わったキャッシュを削除する。 pyfltr: allow-comment

Claude Codeは`plugin install`と`plugin update`で`<cache>/<marketplace>/<name>/<version>/`を新設するだけで、
更新前のキャッシュを削除しない。一方、起動中のClaude Codeセッションは、起動時に解決したキャッシュを
`hooks.json`と`.mcp.json`の`${CLAUDE_PLUGIN_ROOT}`から参照し続ける。その実体をすぐ削除すると
そのセッションのhookとMCPが失敗する。`claude_plugin_references`が参照の終了を判定できたキャッシュだけを削除する。

導入時刻には各キャッシュの`.claude-plugin/plugin.json`のmtimeを用いる。ディレクトリ自体のmtimeは
`uv run`が`.venv`などを作成するたびに更新され、導入時刻を表さないためである。
`plugin.json`を欠くキャッシュだけはディレクトリのmtimeで代替する。
"""

import json
import logging
import shutil
from pathlib import Path

from pytools._internal import claude_common, claude_plugin_references, log_format, plugin_cache_versions, post_apply_outcome

logger = logging.getLogger(__name__)

_TAG = "plugin cache"
_INSTALLED_PLUGINS_PATH = claude_common.INSTALLED_PLUGINS_PATH


def run() -> post_apply_outcome.PostApplyOutcome:
    current_paths = _current_install_paths()
    if current_paths is None:
        return post_apply_outcome.PostApplyOutcome()
    cache_root = _INSTALLED_PLUGINS_PATH.parent / "cache"
    try:
        cache_resolved = cache_root.resolve()
    except OSError as error:
        logger.warning(
            log_format.format_status(
                _TAG,
                f"cacheディレクトリを解決できないためスキップ: {error}。"
                f"キャッシュの整理を見送り、処理は継続します。{cache_root}のアクセス権を確認してupdate-dotfilesを再実行してください。",
            )
        )
        return post_apply_outcome.PostApplyOutcome()

    removed = 0
    held = 0
    failures: list[str] = []
    for marketplace, name in sorted(current_paths):
        plugin_dir = cache_root / marketplace / name
        if any(_is_link_like(directory) for directory in (plugin_dir, plugin_dir.parent)):
            continue
        plugin_dir = plugin_dir.resolve()
        if cache_resolved not in plugin_dir.parents:
            continue
        with claude_plugin_references.cache_lock(plugin_dir):
            try:
                refreshed = _current_install_paths()
                if refreshed is None:
                    continue
                installed = {
                    current
                    for path in refreshed.get((marketplace, name), ())
                    if _resolve(path.parent) == plugin_dir and (current := _resolve(path)).parent == plugin_dir
                }
                if not installed:
                    continue
                for current in installed:
                    claude_plugin_references.mark_current(current)
                registered_under_any_name = {_resolve(path) for paths in refreshed.values() for path in paths}
                retired = [
                    entry for entry in _retired_versions(plugin_dir, installed) if entry[0] not in registered_under_any_name
                ]
            except OSError as error:
                failures.append(f"登録済み導入先の保持者記録を失効できないため {marketplace}/{name} を保持: {error}")
                continue
            processes = claude_plugin_references.scan() if retired else ()
            for version_dir, _successor_at in retired:
                reasons = claude_plugin_references.holding_reasons(processes, version_dir, retired=True)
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
                try:
                    if _remove_version_dir(version_dir, cache_resolved):
                        removed += 1
                except OSError as error:
                    failures.append(f"{log_format.home_short(version_dir)} の削除に失敗: {error}")
    if held:
        logger.info("plugin cache: 参照中のキャッシュ %d 件を保持。参照終了後の通常更新で自動整理します。", held)
    return post_apply_outcome.PostApplyOutcome(
        changed=removed > 0,
        deferred=held > 0,
        failure=" / ".join(failures) or None,
        next_action=(
            "表示されたキャッシュを参照するClaude Codeセッションを終了し、"
            "書込権限を確認してupdate-dotfilesを再実行してください。"
            if failures
            else None
        ),
    )


def _current_install_paths() -> dict[tuple[str, str], set[Path]] | None:
    """`installed_plugins.json`から`(marketplace, name)`ごとの現行`installPath`の集合を返す。"""
    try:
        data = json.loads(_INSTALLED_PLUGINS_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as error:
        logger.warning(
            log_format.format_status(
                _TAG,
                f"plugin一覧を読み込めないためキャッシュの整理を見送り、処理は継続します: {error}。"
                f"{_INSTALLED_PLUGINS_PATH}のJSONと読取権限を確認し、"
                "Claude Codeでplugin一覧を正常に読み込める状態にしてからupdate-dotfilesを再実行してください。",
            )
        )
        return None
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        logger.warning(
            log_format.format_status(
                _TAG,
                "plugin一覧の構造が想定と異なるためキャッシュの整理を見送り、処理は継続します。"
                f"{_INSTALLED_PLUGINS_PATH}の内容とClaude Codeのバージョンを添えてdotfilesの作者へ報告してください。",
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


def _retired_versions(plugin_dir: Path, installed: set[Path]) -> list[tuple[Path, float]]:
    try:
        candidates = [child for child in plugin_dir.iterdir() if not _is_link_like(child) and child.is_dir()]
    except FileNotFoundError:
        return []
    return plugin_cache_versions.retired(candidates, installed, ".claude-plugin/plugin.json")


def _remove_version_dir(version_dir: Path, cache_resolved: Path) -> bool:
    try:
        version_dir.resolve().relative_to(cache_resolved)
    except OSError, ValueError:
        logger.info(
            log_format.format_status(
                log_format.home_short(version_dir),
                "cache配下ではないため削除をスキップ。保護対象として保持したため対応不要です（処理は継続した）。",
            )
        )
        return False
    shutil.rmtree(version_dir)
    logger.info(log_format.format_status(log_format.home_short(version_dir), "回収対象のキャッシュを削除"))
    return True


def _is_link_like(path: Path) -> bool:
    """シンボリックリンクまたはWindowsのディレクトリジャンクションかを返す。"""
    if path.is_symlink():
        return True
    return path.is_junction()


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path
