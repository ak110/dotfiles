"""世代を切り替えるログファイルへ、秘匿値を伏せて書く部品。agents_serverと`atk serve`が共有する。

依存の導入前に動く起動ランチャーも読み込むため、標準ライブラリと`_common`の同じ条件のモジュールだけに依存する。
pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import io
import logging
import logging.handlers
import os
import pathlib
import queue
import threading
from typing import Any, TextIO

from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.file_lock import acquire_lock, release_lock

_failure = threading.local()


def lock_path(path: pathlib.Path) -> pathlib.Path:
    """書き込みと世代の切り替えの排他に使うファイル。Windowsでは読み取り側も、切り替えを妨げないよう同じロックを取る。

    pyfltr: allow-comment
    """
    return pathlib.Path(f"{path}.lock")


class _RedactingFileHandler(logging.handlers.RotatingFileHandler):
    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))

    def emit(self, record: logging.LogRecord) -> None:
        # 本体のhandleを排他区間外へ残すと、別プロセスの回転後も旧世代へ書き続ける。  # pyfltr: allow-comment
        try:
            with lock_path(pathlib.Path(self.baseFilename)).open("a+", encoding="utf-8") as lock_file:
                acquire_lock(lock_file)
                try:
                    super().emit(record)
                finally:
                    try:
                        if self.stream is not None:
                            self.stream.close()
                    finally:
                        self.stream = None
                        release_lock(lock_file)
        except OSError:
            self.handleError(record)

    def handleError(self, record: logging.LogRecord) -> None:
        _failure.reporting = True
        try:
            super().handleError(record)
        finally:
            _failure.reporting = False


class LogFileHandler(logging.Handler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__()
        kwargs["delay"] = True
        self._sink = _RedactingFileHandler(*args, **kwargs)
        self.baseFilename = self._sink.baseFilename
        self._records: queue.Queue[logging.LogRecord | None] = queue.Queue()
        self._accepting = True
        self._worker = threading.Thread(
            target=self._write_records, name=f"{pathlib.Path(self.baseFilename).stem}-log", daemon=True
        )
        self._worker.start()

    def _write_records(self) -> None:
        while (record := self._records.get()) is not None:
            try:
                self._sink.handle(record)
            finally:
                self._records.task_done()
        self._records.task_done()

    def emit(self, record: logging.LogRecord) -> None:
        if not self._accepting:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._records.join()
            self._sink.handle(record)
        else:
            self._records.put(record)

    def setFormatter(self, fmt: logging.Formatter | None) -> None:
        super().setFormatter(fmt)
        self._sink.setFormatter(fmt)

    def flush(self) -> None:
        self._records.join()
        self._sink.flush()

    def close(self) -> None:
        self.acquire()
        try:
            if self._accepting:
                self._accepting = False
                self._records.put(None)
        finally:
            self.release()
        self._worker.join()
        self._sink.close()
        super().close()


def journal_connected(stream: TextIO) -> bool:
    """出力先がsystemdのjournalか。子プロセスも環境変数を継ぐため、実際の出力先と照合する。  pyfltr: allow-comment"""
    try:
        stat = os.fstat(stream.fileno())
    except OSError, ValueError:
        return False
    return os.environ.get("JOURNAL_STREAM") == f"{stat.st_dev}:{stat.st_ino}"


def journal_lines(text: str, level: int) -> str:
    """journalは1行を1件として重大度を読むため、全ての行に接頭辞（sd-daemonの`<3>`など）を付ける。  pyfltr: allow-comment"""
    severity = next(
        (
            number
            for floor, number in ((logging.CRITICAL, 2), (logging.ERROR, 3), (logging.WARNING, 4), (logging.INFO, 6))
            if level >= floor
        ),
        7,
    )
    return "\n".join(f"<{severity}>{line}" for line in text.split("\n"))


class JournalFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return journal_lines(super().format(record), record.levelno)


class StderrRecorder(io.TextIOBase):
    """標準エラーへ直接書かれた文を、元の出力先とログファイルの両方へ書く。  pyfltr: allow-comment"""

    def __init__(self, stream: TextIO, handler: logging.Handler, *, journal: bool = False) -> None:
        super().__init__()
        self._stream = stream
        self._handler = handler
        self._journal = journal
        self._pending = threading.local()

    def fileno(self) -> int:
        return self._stream.fileno()

    def isatty(self) -> bool:
        return self._stream.isatty()

    def writable(self) -> bool:
        return True

    def write(self, text: str, /) -> int:
        # ログの書き込みの失敗の報告をログへ書くと、失敗を繰り返して終わらない。  pyfltr: allow-comment
        reporting = getattr(_failure, "reporting", False)
        if reporting or not self._journal:
            self._stream.write(text)
        if reporting:
            return len(text)
        pending = getattr(self._pending, "text", "") + text
        self._pending.text = "" if pending.endswith("\n") else pending
        if pending.endswith("\n") and (message := pending.rstrip()):
            level = {"失敗: ": logging.ERROR, "警告: ": logging.WARNING}.get(message[:4], logging.INFO)
            if self._journal:
                self._stream.write(journal_lines(message, level) + "\n")
            self._handler.handle(logging.LogRecord("stderr", level, "", 0, message, None, None))
        return len(text)

    def flush(self) -> None:
        self._stream.flush()
