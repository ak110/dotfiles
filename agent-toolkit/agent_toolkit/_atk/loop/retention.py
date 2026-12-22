"""process-loopが状態ディレクトリへ書く記録の片付け。  pyfltr: allow-comment

スーパーバイザーが、起動時に旧方式（旧スケジューラーと巡回の所有）の記録を消し、起こしの周期で現行の記録の期限切れを消す。
状態ディレクトリの位置を知り、process-loopを動かしたホストで常駐するのはスーパーバイザーだけなので、片付けもスーパーバイザーが持つ。
保持期間と対象の理由は`docs/development/design-process-loop.md`の「記録の保持」にある。
公開の担当の稼働は照会せず、担当が実行中に書き直すファイルの最終更新で守る。
消せないファイルは表示して進行を止めない。次の起動か周期で消し直す。
"""

from __future__ import annotations

import contextlib
import pathlib
import shutil
from collections.abc import Callable, Iterable

RETENTION_SECONDS = 7 * 86400.0
"""現行の記録を最終更新から残す期間。  pyfltr: allow-comment"""
SWEEP_INTERVAL_SECONDS = 3600.0

LEGACY_LOOP_ENTRIES = (
    "events.jsonl",
    "state.json",
    "cursor.json",
    "wait.log",
    "run.lock",
    "runner.json",
    "judgments",
    "reports",
    "requests",
    "responses",
    "inbox",
    "supervisor/inbox",
)
"""`process-loop/`配下の旧方式の記録。  pyfltr: allow-comment

直下で現行なのは`service.lock`・`lanes/`・`publications/`・`supervisor/`だけである。
`supervisor/inbox`は`tell`の旧受付箱で、伝言はprivate-notesの共有の受付へ移った（`message_box.py`）。
"""
LEGACY_STATE_ENTRIES = (
    "process-loop.s7-trial1",
    "process-loop-predecessors",
    "process-loop-ownership",
    "process-loop-alerts.log",
    "process-loop-inspection.log",
    "process-loop-review.log",
    "process-loop-schedule-baseline.json",
    "process-loop-schedule.json",
    "process-loop-schedule.lock",
)
"""状態ディレクトリ直下の旧方式の記録。  pyfltr: allow-comment"""
SUPERVISOR_EXPIRING = ("events", "launch", "handoffs", "work", "commands")
"""スーパーバイザーの記録のうち、ファイルごとに最終更新から期限で消すディレクトリ。  pyfltr: allow-comment"""

Report = Callable[[str], None]


def remove_legacy(state_dir: pathlib.Path, report: Report) -> list[pathlib.Path]:
    """旧方式の記録を消し、消したパスを返す。なければ何もしない。  pyfltr: allow-comment"""
    loop = state_dir / "process-loop"
    removed = []
    for path in [loop / name for name in LEGACY_LOOP_ENTRIES] + [state_dir / name for name in LEGACY_STATE_ENTRIES]:
        if _remove(path, report):
            removed.append(path)
    return removed


def sweep(
    loop: pathlib.Path,
    now: float,
    keep: Iterable[pathlib.Path],
    registered_lanes: set[str] | None,
    report: Report,
) -> list[pathlib.Path]:
    """`process-loop/`配下の現行の記録のうち、最終更新から保持期間を過ぎたものを消し、消したパスを返す。

    `keep`（未配達の項目と今の世代の引き継ぎ）は期限を過ぎても消さない。
    `process-loop/lanes/`は、レーンの登録に名前がなく、中の最新の更新も期限を過ぎたディレクトリだけを消す。
    登録を読めない時（`registered_lanes`がNone）は`lanes/`に触れない。  pyfltr: allow-comment
    """
    cutoff = now - RETENTION_SECONDS
    kept = {_key(path) for path in keep}
    removed: list[pathlib.Path] = []
    supervisor = loop / "supervisor"
    for name in SUPERVISOR_EXPIRING:
        removed += _expire_files(supervisor / name, cutoff, kept, report)
    for directory in supervisor.glob("release-*"):
        # 定時便の試行は、再開と検収で続けて読むため、中の最新の更新で期限を数える。  # pyfltr: allow-comment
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
            _remove_if_empty(directory)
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
    """ディレクトリ配下のファイルを最終更新で消し、空になった下位のディレクトリも消す。  pyfltr: allow-comment

    起点のディレクトリは残す。
    """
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
            _remove_if_empty(path)
    return removed


def _remove_if_empty(directory: pathlib.Path) -> None:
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
