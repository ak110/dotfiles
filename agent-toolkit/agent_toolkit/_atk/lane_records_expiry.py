"""回収を終えたレーンの記録（`<状態ディレクトリ>/lanes/<session_id>/`）の期限掃引。  pyfltr: allow-comment

回収の後は、回収結果の索引`cleanup-result.json`、ロック、統合時のコマンドの出力だけが残る。
索引が指す回収結果はmanaged-tempの期限で消え、`lane_records.list_resources`は消えた結果を期限切れとして扱うため、
記録ごと消しても回収の判定は変わらない。
"""

from __future__ import annotations

import logging
import os
import pathlib
import shutil

from agent_toolkit._atk.lane_records import ID
from agent_toolkit._common import unused_locks

CLEANUP_RESULT_NAME = "cleanup-result.json"
OPERATION_LOCK_NAME = "operation.lock"


def sweep_retired_lane_records(state_root: pathlib.Path, cutoff: float) -> None:
    try:
        directories = tuple((state_root / "lanes").iterdir())
    except OSError:
        return
    for directory in directories:
        if not directory.is_dir() or directory.is_symlink() or not ID.fullmatch(directory.name):
            continue
        try:
            if not _retired(directory, cutoff):
                continue
            lock = directory / OPERATION_LOCK_NAME
            if lock.is_file():
                unused_locks.remove_if_unused(
                    lock, unused=lambda directory=directory: _retired(directory, cutoff), target=directory
                )
            else:
                shutil.rmtree(directory)
        except OSError as exc:
            _LOG.warning(
                "回収済みレーンの記録を削除できませんでした: path=%s error=%s。"
                "次の操作: 記録の使用状況と書込権限を確認し、使用中なら保持する。"
                "解消できない場合はこのログを添えて管理者へ報告する。",
                directory,
                exc,
            )


def _retired(directory: pathlib.Path, cutoff: float) -> bool:
    files = _files_under(directory)
    if any(path.parent == directory and path.suffix == ".json" and path.name != CLEANUP_RESULT_NAME for path in files):
        return False
    return all(path.stat().st_mtime < cutoff for path in files) and directory.stat().st_mtime < cutoff


def _files_under(directory: pathlib.Path) -> tuple[pathlib.Path, ...]:
    def fail(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise error

    return tuple(
        pathlib.Path(parent, name) for parent, _directories, names in os.walk(directory, onerror=fail) for name in names
    )


_LOG = logging.getLogger("agent-toolkit.lanes.expiry")
