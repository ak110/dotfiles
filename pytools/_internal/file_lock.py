import contextlib
import os
import pathlib
import time
import typing


@contextlib.contextmanager
def exclusive_file_lock(path: pathlib.Path) -> typing.Generator[None]:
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
        """待つ指定の`LK_LOCK`は1秒ごとにしか試し直さないため、待たない指定を短い間隔で繰り返す。
        pyfltr: allow-comment(外部制約)
        """
        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                return
            except OSError:
                time.sleep(0.05)

    def _release(handle: typing.IO[typing.Any]) -> None:
        handle.seek(0)
        with contextlib.suppress(OSError):
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]

else:
    import fcntl

    def _acquire(handle: typing.IO[typing.Any]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)

    def _release(handle: typing.IO[typing.Any]) -> None:
        with contextlib.suppress(OSError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
