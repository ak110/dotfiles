"""process-loopが状態ディレクトリへ書く記録の片付け。

スーパーバイザーが、起こしの周期で期限切れの記録を消す。
状態ディレクトリの位置を知り、process-loopを動かしたホストで常駐するのはスーパーバイザーだけなので、片付けもスーパーバイザーが持つ。
保持期間と対象の理由は`docs/development/design-process-loop.md`の「記録の保持」にある。
公開の担当の稼働は照会せず、担当が実行中に書き直すファイルの最終更新で守る。
消せないファイルは表示して進行を止めない。次の起動か周期で消し直す。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import pathlib
import shutil
from collections.abc import Callable, Iterable

RETENTION_SECONDS = 7 * 86400.0
SWEEP_INTERVAL_SECONDS = 3600.0

SUPERVISOR_EXPIRING = ("events", "launch", "handoffs", "work", "commands", "audit/history")

Report = Callable[[str], None]


def sweep(
    loop: pathlib.Path,
    now: float,
    keep: Iterable[pathlib.Path],
    registered_lanes: set[str] | None,
    report: Report,
) -> list[pathlib.Path]:
    cutoff = now - RETENTION_SECONDS
    kept = {_key(path) for path in keep}
    removed: list[pathlib.Path] = []
    supervisor = loop / "supervisor"
    for name in SUPERVISOR_EXPIRING:
        removed += _expire_files(supervisor / name, cutoff, kept, report)
    for directory in _children(supervisor):
        if not directory.name.startswith(("release-", "merge-queue-")) or not directory.is_dir():
            continue
        if _key(directory) not in kept and _latest_mtime(directory) < cutoff and _remove(directory, report):
            removed.append(directory)
    publications = loop / "publications"
    for directory in _children(publications):
        if directory.is_dir():
            try:
                (directory / "pending.md").lstat()
            except FileNotFoundError:
                pass
            except OSError as error:
                report(f"公開の引き継ぎを確認できないため保持する: {directory}: {error}")
                continue
            else:
                continue
            removed += _expire_files(directory, cutoff, kept, report)
            _remove_if_empty(directory, cutoff)
    if registered_lanes is not None:
        for directory in _children(loop / "lanes"):
            if directory.name in registered_lanes or _latest_mtime(directory) >= cutoff:
                continue
            if _remove(directory, report):
                removed.append(directory)
    return removed


def _key(path: pathlib.Path) -> str:
    return str(path.absolute())


def _children(directory: pathlib.Path) -> list[pathlib.Path]:
    try:
        return sorted(directory.iterdir())
    except OSError:
        return []


def _mtime(path: pathlib.Path) -> float | None:
    try:
        return path.lstat().st_mtime
    except OSError:
        return None


def _latest_mtime(directory: pathlib.Path) -> float:
    times = [_mtime(directory) or 0.0]
    if directory.is_dir() and not directory.is_symlink():
        times += [_mtime(path) or 0.0 for path in directory.rglob("*")]
    return max(times)


def _expire_files(directory: pathlib.Path, cutoff: float, kept: set[str], report: Report) -> list[pathlib.Path]:
    if not directory.is_dir() or directory.is_symlink():
        return []
    removed = []
    for path in sorted(directory.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            continue
        modified = _mtime(path)
        if modified is None or modified >= cutoff or _key(path) in kept:
            continue
        if _remove(path, report):
            removed.append(path)
    for path in sorted(directory.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_dir() and not path.is_symlink():
            _remove_if_empty(path, cutoff)
    return removed


def _remove_if_empty(directory: pathlib.Path, cutoff: float) -> None:
    modified = _mtime(directory)
    if modified is None or modified >= cutoff:
        return
    with contextlib.suppress(OSError):
        directory.rmdir()


def _remove(path: pathlib.Path, report: Report) -> bool:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
        else:
            return False
    except OSError as error:
        report(f"process-loopの古い記録を消せない（次の機会に消し直す）: {path}: {error}")
        return False
    return True
