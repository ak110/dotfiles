"""chezmoiは配布元から削除されたファイルをdestination側から自動削除しないため、過去に配布して不要になったファイルを追従
して削除する仕組みを提供する。 pyfltr: allow-comment(外部制約)
"""

import dataclasses
import datetime
import errno
import hashlib
import logging
from collections.abc import Iterable
from pathlib import Path

from pytools._internal import common, log_format

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class RemovedPath:
    path: Path
    registered: datetime.date
    empty_dir_only: bool = False


@dataclasses.dataclass(frozen=True)
class RemovedPathIfContent:
    path: Path
    registered: datetime.date
    expected: bytes | str
    windows_only: bool = False


def _report_failure(failures: list[str] | None, message: str) -> None:
    if failures is None:
        logger.info("%s（スキップして続行した）", message, extra=log_format.SHOW)
    else:
        failures.append(message)


def _resolve_base(base_dir: Path, failures: list[str] | None) -> Path | None:
    if not base_dir.exists():
        return None
    try:
        return base_dir.resolve()
    except OSError as error:
        _report_failure(failures, f"{base_dir} の検査に失敗: {error}")
        return None


def cleanup_paths(base_dir: Path, relative_paths: Iterable[Path], *, failures: list[str] | None = None) -> int:
    base_resolved = _resolve_base(base_dir, failures)
    if base_resolved is None:
        return 0
    removed = 0
    for rel in relative_paths:
        target = base_dir / rel
        try:
            is_link_like = common.is_link_like(target)
            if not target.exists() and not is_link_like:
                logger.debug("%s は存在しないためスキップ", target)
                continue
            if is_link_like:
                target.parent.resolve().relative_to(base_resolved)
            else:
                target.resolve().relative_to(base_resolved)
        except ValueError:
            logger.warning(
                "%s は %s 配下ではないためスキップします。リンク先を確認し、残す場合は対応不要です", target, base_dir
            )
            continue
        except OSError as error:
            _report_failure(failures, f"{target} の検査または削除に失敗: {error}")
            continue
        try:
            if is_link_like:
                common.remove_link_like(target)
            elif target.is_dir():
                if any(target.iterdir()):
                    continue
                target.rmdir()
            else:
                target.unlink()
        except OSError as error:
            _report_failure(failures, f"{target} の検査または削除に失敗: {error}")
            continue
        logger.info(log_format.format_status(log_format.home_short(target), "旧配布物を削除"))
        removed += 1
    return removed


def cleanup_empty_dirs(base_dir: Path, relative_dirs: Iterable[Path], *, failures: list[str] | None = None) -> int:
    base_resolved = _resolve_base(base_dir, failures)
    if base_resolved is None:
        return 0
    removed = 0
    for rel in relative_dirs:
        target = base_dir / rel
        try:
            if common.is_link_like(target) or not target.is_dir():
                continue
            if target.resolve().relative_to(base_resolved) != rel:
                continue
            if any(target.iterdir()):
                continue
            target.rmdir()
        except FileNotFoundError:
            continue
        except ValueError:
            logger.warning(
                "%s は %s 配下ではないためスキップします。リンク先を確認し、残す場合は対応不要です", target, base_dir
            )
            continue
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                _report_failure(failures, f"{target} の検査または削除に失敗: {error}")
            continue
        logger.info(log_format.format_status(log_format.home_short(target), "空の旧配布先を削除"))
        removed += 1
    return removed


def _content_matches(actual: bytes, expected: bytes | str) -> bool:
    if isinstance(expected, bytes):
        return actual == expected or actual.replace(b"\r\n", b"\n") == expected
    return (
        hashlib.sha256(actual).hexdigest() == expected or hashlib.sha256(actual.replace(b"\r\n", b"\n")).hexdigest() == expected
    )


def cleanup_paths_if_content_matches(
    base_dir: Path, expected: dict[Path, bytes | str], *, failures: list[str] | None = None
) -> int:
    base_resolved = _resolve_base(base_dir, failures)
    if base_resolved is None:
        return 0
    removed = 0
    for rel, expected_content in expected.items():
        target = base_dir / rel
        try:
            if not target.exists() and not target.is_symlink():
                logger.debug("%s は存在しないためスキップ", target)
                continue
            if target.resolve().relative_to(base_resolved) != rel:
                continue
        except ValueError:
            logger.warning(
                "%s は %s 配下ではないためスキップします。リンク先を確認し、残す場合は対応不要です", target, base_dir
            )
            continue
        except OSError as error:
            _report_failure(failures, f"{target} の検査または削除に失敗: {error}")
            continue
        try:
            if not target.is_file() or common.is_link_like(target):
                logger.info("%s は通常ファイルではないためスキップします。保護対象として保持したため対応不要です", target)
                continue
            actual_bytes = target.read_bytes()
        except OSError as error:
            _report_failure(failures, f"{target} の検査または削除に失敗: {error}")
            continue
        if not _content_matches(actual_bytes, expected_content):
            logger.warning(
                "%s はユーザーによる編集の可能性があるためスキップします。"
                "不要であることを確認した場合だけ、このパスを手動で削除してください",
                log_format.home_short(target),
            )
            continue
        try:
            target.unlink()
        except OSError as error:
            _report_failure(failures, f"{target} の検査または削除に失敗: {error}")
            continue
        logger.info(log_format.format_status(log_format.home_short(target), "旧配布物を削除"))
        removed += 1
    return removed
