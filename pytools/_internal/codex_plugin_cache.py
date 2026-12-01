"""Codexのplugin cacheの版ディレクトリを退避・復元・回収する。 pyfltr: allow-comment"""

import contextlib
import logging
import re
import shutil
from pathlib import Path

from pytools._internal import (
    claude_plugin_references,
    codex_processes,
    log_format,
    plugin_cache_versions,
    post_apply_outcome,
    setup_codex_links,
)

logger = logging.getLogger(__name__)

DEFERRED_RETRY = "更新担当は利用中のセッションを終了させず、対象を利用するCodexが終了した後に`update-dotfiles`を再実行する。"

# `atk-hook`の復旧が中断して残す`.<version>-restore-*`などの`.`で始まる名前は版として扱わない。  # pyfltr: allow-comment
VERSION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\Z")


REMOVING_SUFFIX = "~removing"


def valid_version_name(value: str) -> bool:
    return VERSION_PATTERN.fullmatch(value) is not None


def path_exists(path: Path) -> bool:
    return path.exists() or path.is_symlink() or setup_codex_links._is_link_like(path)  # pylint: disable=protected-access


def is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    return path.is_junction()


def unlink(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    else:
        path.rmdir()


def prune_retired_versions(cache_root: Path, keep: set[str]) -> bool:
    """現行版・直近の導入版を除き、稼働中のプロセスが使わない旧版を削除する。 pyfltr: allow-comment

    稼働中のCodexは起動時に現行だったversionを使い続けるため、最も早く起動したCodexより後に後継が導入されたversionも残す。
    削除は旧versionを`~removing`の名前へ移してから行う。Windowsでは使用中のファイルを含む版の移動が失敗するため、
    その版は残し、移した後に削除が途中で止まっても欠けた版を元のパスに残さない。
    """
    if is_link(cache_root) or is_link(cache_root.parent):
        return False
    for leftover in cache_root.glob(f"*{REMOVING_SUFFIX}"):
        remove_detached(leftover)
    if not cache_root.is_dir():
        return False
    versions = [path for path in cache_root.iterdir() if valid_version_name(path.name) and not is_link(path) and path.is_dir()]
    keep_paths = {(cache_root / name).resolve() for name in keep}
    retired = plugin_cache_versions.retired(versions, keep_paths, ".codex-plugin/plugin.json")
    if not retired:
        return False
    earliest_start = earliest_codex_start()
    processes = claude_plugin_references.scan()
    removed = False
    for version_dir, successor_at in retired:
        if successor_at >= earliest_start or claude_plugin_references.direct_references(processes, version_dir):
            logger.info(
                log_format.format_status(
                    log_format.home_short(version_dir),
                    "稼働中のプロセスが使う可能性があるため旧versionを保持。"
                    "参照の終了後に実行するupdate-dotfilesで削除するため、対応不要です（処理は継続した）。",
                ),
                extra=log_format.LOG_ONLY,
            )
            continue
        removed = detach_version(version_dir) or removed
    return removed


def detach_version(version_dir: Path) -> bool:
    """旧versionを`~removing`の名前へ移して削除し、元のパスから外せたかを返す。 pyfltr: allow-comment"""
    detached = version_dir.with_name(version_dir.name + REMOVING_SUFFIX)
    try:
        version_dir.rename(detached)
    except OSError as error:
        logger.info(
            log_format.format_status(
                log_format.home_short(version_dir),
                f"名前を変更できないため旧versionを保持: {error}。"
                "使用中の場合は使用の終了後に実行するupdate-dotfilesで削除するため、対応不要です（処理は継続した）。",
            ),
            extra=log_format.LOG_ONLY,
        )
        return False
    if remove_detached(detached):
        logger.info(log_format.format_status(log_format.home_short(version_dir), "旧versionを削除"))
    return True


def retire_shadowing_versions(cache_root: Path, version: str) -> tuple[str, ...]:
    """目標versionより文字列の順で後ろに並ぶ旧versionを削除し、使用中で残した版の名前を返す。 pyfltr: allow-comment

    Codex 0.172.0は版ディレクトリの名前を文字列の順で比べて最大のものを使い、版の数値の大小、manifest、更新時刻を見ない。
    そのため桁の繰り上がり（`2.326.0.9995`→`2.326.0.10035`）の前の版が残ると、導入した版より旧版を選び続ける。
    稼働中のCodexとプロセスが参照する版は消すと動作中のセッションのhookが失われるため残し、参照の終了後の実行へ回す。
    """
    if is_link(cache_root) or not cache_root.is_dir():
        return ()
    shadowing = sorted(
        path
        for path in cache_root.iterdir()
        if valid_version_name(path.name) and not is_link(path) and path.is_dir() and path.name > version
    )
    if not shadowing:
        return ()
    running = bool(codex_sessions_using_plugin())
    processes = claude_plugin_references.scan()
    kept: list[str] = []
    for version_dir in shadowing:
        if running or claude_plugin_references.direct_references(processes, version_dir) or not detach_version(version_dir):
            kept.append(version_dir.name)
    return tuple(kept)


def earliest_codex_start() -> float:
    """plugin実体を使い得る稼働中のCodexのうち、最も早い起動時刻を返す。 pyfltr: allow-comment

    起動時刻を取得できないCodexがあれば、全versionを使い得るものとして負の無限大を返す。
    """
    earliest = float("inf")
    for process in codex_processes.codex_processes():
        if process.role == "update-loop":
            continue
        if process.started_at is None:
            return float("-inf")
        earliest = min(earliest, process.started_at)
    return earliest


def remove_detached(path: Path) -> bool:
    """元のパスから切り離した旧versionを削除し、成否を返す。 pyfltr: allow-comment

    失敗しても次回の実行が削除するため、警告して続行する。
    """
    try:
        remove_tree(path)
    except OSError as error:
        logger.warning(
            log_format.format_status(
                log_format.home_short(path),
                f"旧versionの削除に失敗: {error}。利用中の版には影響しません。"
                "次回のupdate-dotfilesが再び削除します（処理は継続した）。",
            )
        )
        return False
    return True


def snapshot_plugin_caches(cache_root: Path, saved_root: Path, target_version: str) -> None:
    """CLI更新前の通常versionディレクトリを退避する。 pyfltr: allow-comment

    目標versionはCLIが置き換えるため元の場所に残して複製し、`plugin add`の失敗時に戻せるようにする。
    使用中で移動できない版も元の場所に残して複製し、復元で補えるよう`~copied`の印を付ける。
    """
    if not cache_root.is_dir():
        return
    saved_root.mkdir(parents=True, exist_ok=True)
    for path in cache_root.iterdir():
        if not path.is_dir() or is_link(path) or not valid_version_name(path.name):
            continue
        if path.name != target_version:
            # Windowsは使用中のファイルを含むディレクトリを移動できないため、移動できない版は複製する。  # pyfltr: allow-comment
            with contextlib.suppress(OSError):
                path.rename(saved_root / path.name)
            if path.exists():
                (saved_root / f"{path.name}~copied").touch()
        if path.exists():
            shutil.copytree(path, saved_root / path.name, symlinks=True)


def restore_plugin_caches(cache_root: Path, saved_root: Path, *, installed_version: str | None, rollback: bool) -> None:
    """退避したversionを元のパスへ戻し、退避先を削除する。 pyfltr: allow-comment

    `rollback`では元のパスに現れた内容を退避した内容で置き換え、それ以外では既存の内容を残す。
    置き換えの途中で失敗した版は印を残し、次回の実行も途中まで消えた元のパスより退避した内容を優先する。
    複製で退避した使用中の版（`~copied`の印）は、CLIが元のパスを途中まで消しても使用中のファイルが残って置き換えられないため、
    元のパスに無いファイルだけを退避した内容から補う。
    `installed_version`の退避はCLIが作成した内容を残すため戻さない。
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
            remove_tree(staging)
        copied = copied_marker.exists()
        if (rollback or replace_marker.exists()) and not copied and path_exists(destination):
            replace_marker.touch()
            remove_tree(destination)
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
            # cacheが別ボリュームへのリンクやマウントの配下にあると名前の変更ができないため、  # pyfltr: allow-comment
            # 複製を仕上げてから元のパスへ置き、その後に退避を削除する。  # pyfltr: allow-comment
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


def remove_tree(path: Path) -> None:
    if is_link(path):
        unlink(path)
    else:
        shutil.rmtree(path)


def codex_sessions_using_plugin() -> tuple[str, ...]:
    """除去対象のplugin実体を参照し得る稼働中のCodexプロセスの表示ラベルを返す。 pyfltr: allow-comment

    `plugin remove`はhook・スキル・MCP実体を回収するため、参照するプロセスが1件でもあれば除去を延期する。
    参照の有無はホストの役割と無関係に、プロセスの役割だけで判定する。
    管理daemon自体の生存と、pluginを使うセッションの生存を分けて判定する。
    `session`の役割（判定素材を取得できないプロセスを含む）だけを数える。
    """
    return tuple(process.label for process in codex_processes.codex_processes() if process.role == "session")


def shadowing_notice(plugin_id: str, version: str, kept: tuple[str, ...]) -> post_apply_outcome.PostApplyNotice:
    names = "、".join(kept)
    logger.warning(
        log_format.format_status(
            plugin_id,
            f"導入した{version}より名前の順で後ろに並ぶ旧version（{names}）が使用中のため残した。"
            f"Codexは新しいセッションでも旧versionを使い続ける。{DEFERRED_RETRY}",
        )
    )
    return post_apply_outcome.PostApplyNotice(
        message=(
            f"{plugin_id}の{version}を導入したが、Codexは名前の順で後ろに並ぶ使用中の旧version（{names}）を選ぶため、"
            "新しいセッションも旧versionを使います。利用中のセッションを守るため旧versionを保持しました。" + DEFERRED_RETRY
        ),
    )
