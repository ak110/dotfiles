import contextlib
import logging
import os
import re
import shutil
from pathlib import Path

from pytools._internal import (
    claude_plugin_references,
    codex_processes,
    common,
    log_format,
    plugin_cache_versions,
    post_apply_outcome,
)

logger = logging.getLogger(__name__)

DEFERRED_RETRY = "更新担当は利用中のセッションを終了させず、対象を利用するCodexが終了した後に`update-dotfiles`を再実行する。"

VERSION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\Z")


REMOVING_SUFFIX = "~removing"


def valid_version_name(value: str) -> bool:
    return VERSION_PATTERN.fullmatch(value) is not None


def path_exists(path: Path) -> bool:
    return path.exists() or path.is_symlink() or common.is_link_like(path)


def _manifest(version_dir: Path) -> Path:
    return version_dir / ".codex-plugin" / "plugin.json"


def stamp_installed(version_dir: Path) -> None:
    """Windowsのファイルの複製は元の更新時刻を保ち、名前の変更も更新時刻を変えないため、導入を終えた時刻を付ける。
    pyfltr: allow-comment(外部制約)
    """
    if _manifest(version_dir).is_file():
        os.utime(_manifest(version_dir))


def last_installed_at(marketplace_cache: Path) -> float | None:
    """バージョンのディレクトリの更新時刻は使い始めた後のファイルの追加でも進むため、マニフェストの時刻で見る。
    pyfltr: allow-comment(判断の理由)
    """
    times = []
    for path in marketplace_cache.glob(str(_manifest(Path("*/*")))):
        with contextlib.suppress(OSError):
            times.append(path.stat().st_mtime)
    return max(times, default=None)


def retired_versions(cache_root: Path, keep: set[str]) -> list[tuple[Path, float]]:
    """稼働中のCodexは起動時に選んだキャッシュを使い続ける。
    Windowsで使用中のファイルを含むキャッシュは移せないため残す。 pyfltr: allow-comment(外部制約)
    """
    if common.is_link_like(cache_root) or common.is_link_like(cache_root.parent):
        return []
    for leftover in cache_root.glob(f"*{REMOVING_SUFFIX}"):
        plugin_cache_versions.remove_detached(leftover)
    if not cache_root.is_dir():
        return []
    versions = [
        path
        for path in cache_root.iterdir()
        if valid_version_name(path.name) and not common.is_link_like(path) and path.is_dir()
    ]
    keep_paths = {(cache_root / name).resolve() for name in keep}
    return plugin_cache_versions.retired(versions, keep_paths, ".codex-plugin/plugin.json")


def prune_retired_versions(retired: list[tuple[Path, float]], updated: dict[Path, str]) -> tuple[bool, dict[Path, list[str]]]:
    shadowing = {path for root, version in updated.items() for path in _shadowing_versions(root, version)}
    if not retired and not shadowing:
        return False, {}
    codex = codex_processes.codex_processes()
    earliest_start = earliest_codex_start(codex)
    running = any(process.role == "session" for process in codex)
    processes = claude_plugin_references.scan()
    kept: dict[Path, list[str]] = {}
    for path in sorted(shadowing):
        if running or claude_plugin_references.direct_references(processes, path) or not detach_version(path):
            kept.setdefault(path.parent, []).append(path.name)
    removed = False
    for version_dir, successor_at in retired:
        if version_dir in shadowing:
            continue
        if successor_at >= earliest_start or claude_plugin_references.direct_references(processes, version_dir):
            logger.info(
                log_format.format_status(
                    log_format.home_short(version_dir),
                    "稼働中のプロセスが使う可能性があるため回収候補を保持。"
                    "参照の終了後に実行するupdate-dotfilesで削除するため、対応不要です（処理は継続した）。",
                ),
                extra=log_format.LOG_ONLY,
            )
            continue
        removed = detach_version(version_dir) or removed
    return removed, kept


def detach_version(version_dir: Path) -> bool:
    return plugin_cache_versions.remove_version(version_dir, version_dir.with_name(version_dir.name + REMOVING_SUFFIX))


def _shadowing_versions(cache_root: Path, version: str) -> tuple[Path, ...]:
    """Codex 0.172.0はディレクトリ名を文字列の順で比べて最大のものを使い、バージョンの数値の大小、マニフェスト、更新
    時刻を見ない。
    例えば`2.326.0.9995`から`2.326.0.10035`に更新しても、両方が残ると`2.326.0.9995`を選び続ける。
    pyfltr: allow-comment(外部制約)
    """
    if common.is_link_like(cache_root) or not cache_root.is_dir():
        return ()
    return tuple(
        path
        for path in cache_root.iterdir()
        if valid_version_name(path.name) and not common.is_link_like(path) and path.is_dir() and path.name > version
    )


def earliest_codex_start(processes: tuple[codex_processes.CodexProcess, ...]) -> float:
    earliest = float("inf")
    for process in processes:
        if process.role == "update-loop":
            continue
        if process.started_at is None:
            return float("-inf")
        earliest = min(earliest, process.started_at)
    return earliest


def snapshot_plugin_caches(cache_root: Path, saved_root: Path, target_version: str) -> None:
    if not cache_root.is_dir():
        return
    saved_root.mkdir(parents=True, exist_ok=True)
    for path in cache_root.iterdir():
        if not path.is_dir() or common.is_link_like(path) or not valid_version_name(path.name):
            continue
        if path.name != target_version:
            # Windowsでは使用中のファイルを含むディレクトリを移動できない。 pyfltr: allow-comment(外部制約)
            with contextlib.suppress(OSError):
                path.rename(saved_root / path.name)
            if path.exists():
                (saved_root / f"{path.name}~copied").touch()
        if path.exists():
            shutil.copytree(path, saved_root / path.name, symlinks=True)


def restore_plugin_caches(cache_root: Path, saved_root: Path, *, installed_version: str | None, rollback: bool) -> None:
    """複製で退避した使用中のキャッシュ（`~copied`の印）は、CLIが元のパスを途中まで消しても使用中のファイルが残って置き
    換えられないため、元のパスにないファイルだけを退避した内容から補う。 pyfltr: allow-comment(判断の理由)
    """
    if not saved_root.is_dir():
        return
    for source in saved_root.iterdir():
        if not source.is_dir():
            continue
        destination = cache_root / source.name
        replace_marker = saved_root / f"{source.name}~replace"
        copied_marker = saved_root / f"{source.name}~copied"
        staging = cache_root / f"{source.name}~restoring"
        if path_exists(staging):
            common.remove_tree(staging)
        copied = copied_marker.exists()
        if (rollback or replace_marker.exists()) and not copied and path_exists(destination):
            replace_marker.touch()
            common.remove_tree(destination)
        if source.name == installed_version or path_exists(destination):
            if copied and source.name != installed_version:
                complete_from_saved(source, destination)
            replace_marker.unlink(missing_ok=True)
            copied_marker.unlink(missing_ok=True)
            shutil.rmtree(source)
            continue
        cache_root.mkdir(parents=True, exist_ok=True)
        try:
            source.rename(destination)
        except OSError:
            shutil.copytree(source, staging, symlinks=True)
            staging.rename(destination)
            replace_marker.unlink(missing_ok=True)
            copied_marker.unlink(missing_ok=True)
            shutil.rmtree(source)
        else:
            replace_marker.unlink(missing_ok=True)
            copied_marker.unlink(missing_ok=True)

    for orphan_marker in (*saved_root.glob("*~replace"), *saved_root.glob("*~copied")):
        orphan_marker.unlink()
    saved_root.rmdir()
    for parent in (saved_root.parent, saved_root.parent.parent):
        with contextlib.suppress(OSError):
            parent.rmdir()


def complete_from_saved(source: Path, destination: Path) -> None:
    for directory, _subdirectories, files in source.walk():
        target = destination / directory.relative_to(source)
        target.mkdir(exist_ok=True)
        for name in files:
            if path_exists(target / name):
                continue
            staging = target / f"{name}~restoring"
            staging.unlink(missing_ok=True)
            shutil.copy2(directory / name, staging, follow_symlinks=False)
            staging.replace(target / name)


def codex_sessions_using_plugin() -> tuple[str, ...]:
    return tuple(process.label for process in codex_processes.codex_processes() if process.role == "session")


def shadowing_notice(plugin_id: str, version: str, kept: list[str]) -> post_apply_outcome.PostApplyNotice:
    names = "、".join(kept)
    logger.warning(
        log_format.format_status(
            plugin_id,
            f"導入した{version}より名前の比較順で後ろにあるキャッシュ（{names}）は、使用中のため残した。"
            f"Codexは次に起動するセッションでも残したキャッシュを優先する。{DEFERRED_RETRY}",
        )
    )
    return post_apply_outcome.PostApplyNotice(
        message=(
            f"{plugin_id}の{version}を導入しました。使用中のセッションを守るため、"
            f"名前の比較順で後ろにあるキャッシュ（{names}）は保持しました。"
            "Codexは次に起動するセッションでも残したキャッシュを優先します。" + DEFERRED_RETRY
        ),
    )
