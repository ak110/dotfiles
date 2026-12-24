"""プロセス間の排他ファイルロック。

POSIXの`fcntl.flock`とWindowsの`msvcrt.locking`の差異を吸収し、
`with`構文でロックを保持する単一のコンテキストマネージャーを提供する。
`agent-toolkit/agent_toolkit/_common/file_lock.py`は同等の機構を持つが別配布物のため参照しない。
"""

import contextlib
import os
import pathlib
import time
import typing


@contextlib.contextmanager
def exclusive_file_lock(path: pathlib.Path) -> typing.Generator[None]:
    """`path`をロックファイルとしてプロセス間の排他ロックを保持する。

    ロックファイルの親ディレクトリがなければ作成する。
    ロックは`with`ブロックを抜けるまで保持し、ブロック内の例外送出時も解放する。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        _acquire(handle)
        try:
            yield
        finally:
            _release(handle)


if os.name == "nt":
    import msvcrt  # type: ignore[import-not-found]

    def _acquire(handle: typing.IO[typing.Any]) -> None:
        """Windows: 先頭1バイトのバイト範囲ロックを取得する。  pyfltr: allow-comment

        待つ指定の`LK_LOCK`は1秒ごとにしか試し直さないため、待たない指定を短い間隔で繰り返す。
        """
        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                return
            except OSError:
                time.sleep(0.05)

    def _release(handle: typing.IO[typing.Any]) -> None:
        """Windows: バイト範囲ロックを解放する。"""
        handle.seek(0)
        with contextlib.suppress(OSError):
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]

else:
    import fcntl

    def _acquire(handle: typing.IO[typing.Any]) -> None:
        """POSIX: ファイル全体への排他ロックを取得する。"""
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)

    def _release(handle: typing.IO[typing.Any]) -> None:
        """POSIX: ファイル全体への排他ロックを解放する。"""
        with contextlib.suppress(OSError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
