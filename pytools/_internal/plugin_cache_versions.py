import logging
from collections.abc import Iterable
from pathlib import Path

from pytools._internal import common, log_format

logger = logging.getLogger(__name__)

_RECENT_VERSIONS = 3


def retired(version_dirs: Iterable[Path], keep: set[Path], manifest: str) -> list[tuple[Path, float]]:
    timed = sorted(((_installed_at(path, manifest), path) for path in version_dirs), key=lambda item: (item[0], item[1].name))
    return [
        (path, successor_at)
        for (_, path), (successor_at, _) in zip(timed[:-_RECENT_VERSIONS], timed[1:], strict=False)
        if path.resolve() not in keep
    ]


def remove_version(version_dir: Path, detached: Path) -> bool:
    """別のプロセスが元のパスへ書き足しても、消しかけのキャッシュが残らないよう、名前を変えてから消す。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        detached.parent.mkdir(exist_ok=True)
        version_dir.rename(detached)
    except OSError as error:
        logger.info(
            log_format.format_status(
                log_format.home_short(version_dir),
                f"名前を変更できないため回収候補を保持: {error}。"
                "使用中の場合は使用の終了後に実行するupdate-dotfilesで削除するため、対応不要です（処理は継続した）。",
            ),
            extra=log_format.LOG_ONLY,
        )
        return False
    if remove_detached(detached):
        logger.info(log_format.format_status(log_format.home_short(version_dir), "回収対象のキャッシュを削除"))
    return True


def remove_detached(path: Path) -> bool:
    try:
        common.remove_tree(path)
    except OSError as error:
        logger.warning(
            log_format.format_status(
                log_format.home_short(path),
                f"退避済みキャッシュの削除に失敗: {error}。使用中のキャッシュには影響しません。"
                "次回のupdate-dotfilesが再び削除します（処理は継続した）。",
            )
        )
        return False
    return True


def _installed_at(version_dir: Path, manifest: str) -> float:
    try:
        return (version_dir / manifest).stat().st_mtime
    except OSError:
        pass
    try:
        return version_dir.stat().st_mtime
    except OSError:
        return float("inf")
