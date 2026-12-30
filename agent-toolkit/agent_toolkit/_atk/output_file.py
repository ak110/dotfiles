from __future__ import annotations

import contextlib
import contextvars
import io
import json
import os
import pathlib
import re
import stat
import sys
import typing
from collections.abc import Callable, Generator
from typing import TextIO

from agent_toolkit._atk import environment, outcome
from agent_toolkit._common import delegated_session, next_action
from agent_toolkit._common.next_action import for_error

AUTO_SAVE_THRESHOLD_BYTES = 48 * 1024
_PREVIEW_REASON_CHARS = 160
_CLAUDE_OUTPUT_FILE = re.compile(r"/tasks/[^/]+\.output$")
_PROGRESS_STREAM: contextvars.ContextVar[TextIO | None] = contextvars.ContextVar("progress_stream", default=None)


def auto_save_threshold_bytes() -> int:
    return 8 * 1024 if environment.is_antigravity_shell() else AUTO_SAVE_THRESHOLD_BYTES


def write_progress(text: str) -> None:
    stream = _PROGRESS_STREAM.get()
    print(text, file=sys.stderr if stream is None else stream, flush=True)


@contextlib.contextmanager
def _progress_delivery() -> Generator[None]:
    original = _PROGRESS_STREAM.get()
    token = _PROGRESS_STREAM.set(sys.stderr if original is None else original)
    try:
        yield
    finally:
        _PROGRESS_STREAM.reset(token)


def save_text(text: str, create_directory: Callable[[], pathlib.Path], *, filename: str) -> pathlib.Path:
    saved = create_directory() / filename
    with saved.open("x", encoding="utf-8", newline="") as stream:
        stream.write(text)
    return saved.resolve()


def estimated_tokens(size_bytes: int) -> int:
    return -(-size_bytes // 3)


def saved_report_text(path: pathlib.Path, *, stderr: bool = False) -> str:
    with path.open(encoding="utf-8", newline="") as stream:
        lines = sum(1 for _line in stream)
    text = f"{'標準エラー保存先' if stderr else '保存先'}: {path}\n{'標準エラー行数' if stderr else '行数'}: {lines}\n"
    size = path.stat().st_size
    if size > auto_save_threshold_bytes():
        text += (
            f"注意: 約{estimated_tokens(size)}トークン（{size}バイト）あり、全文の読取はコンテキストを大きく消費する。"
            "全文を一度に読まず、rgやjqで必要な箇所を探してから、範囲を指定して読め\n"
        )
    return text


def _report_saved(path: pathlib.Path, *, stderr: bool = False) -> int:
    report = saved_report_text(path, stderr=stderr)
    (sys.stderr if stderr else sys.stdout).write(report)
    return auto_save_threshold_bytes() - _utf8_size(report)


@contextlib.contextmanager
def _preview(remaining: int) -> Generator[None]:
    if not environment.is_antigravity_shell():
        yield
        return
    with contextlib.redirect_stdout(io.StringIO()) as buffer:
        yield
    text = buffer.getvalue()
    if _utf8_size(text) <= remaining:
        sys.stdout.write(text)


def _emit(
    text: str,
    create_directory: Callable[[], pathlib.Path],
    *,
    stderr: bool,
    save: bool,
    reserved: int = 0,
    after_save: Callable[[pathlib.Path, int], None] | None = None,
) -> int:
    stream = sys.stderr if stderr else sys.stdout
    if not save:
        stream.write(text)
        return _utf8_size(text)
    try:
        saved = save_text(text, create_directory, filename="stderr.txt" if stderr else "output.txt")
    except Exception as error:  # noqa: BLE001  # 保存の失敗でも本来の全量と終了を保持する
        outcome.report_warning(
            f"出力を自動保存できなかったため全量を表示する: {error}",
            next_action=for_error(error, hint="表示した全量と終了コードは、そのまま使える"),
        )
        stream.write(text)
        return auto_save_threshold_bytes()
    else:
        remaining = _report_saved(saved, stderr=stderr)
        if after_save is not None:
            with _preview(remaining - reserved):
                after_save(saved, remaining - reserved)
            return auto_save_threshold_bytes()
        return auto_save_threshold_bytes() - remaining


def _utf8_size(text: str) -> int:
    return len(text.encode("utf-8"))


class _CountingStream(io.TextIOBase):
    def __init__(self, target: TextIO) -> None:
        self._target = target
        self.size = 0

    def write(self, text: str) -> int:
        self.size += _utf8_size(text)
        return self._target.write(text)

    def flush(self) -> None:
        self._target.flush()

    def isatty(self) -> bool:
        return self._target.isatty()


def _streams_to_save(stdout_size: int, stderr_size: int, limit: int) -> tuple[bool, bool]:
    if stdout_size + stderr_size <= limit:
        return False, False
    if stdout_size >= stderr_size:
        return True, stderr_size > limit
    return stdout_size > limit, True


def _report_error_events(path: pathlib.Path) -> int:
    size = 0
    with path.open(encoding="utf-8", newline="") as stream:
        for raw in stream:
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or event.get("kind") != "error":
                continue
            text, action = event.get("text"), event.get("next_action")
            if isinstance(text, str) and text:
                line = f"失敗: {text}\n"
                sys.stdout.write(line)
                size += _utf8_size(line)
            if isinstance(action, str) and action:
                line = "次の操作: " + action.removeprefix("次の操作:").strip() + "\n"
                sys.stdout.write(line)
                size += _utf8_size(line)
    return size


def _discard_unused(saved: pathlib.Path, discard_directory: Callable[[pathlib.Path], None] | None) -> None:
    try:
        saved.unlink()
        if discard_directory is not None:
            discard_directory(saved.parent)
    except Exception:  # noqa: BLE001, S110  # 保存先は保持期限後の掃引で回収する
        pass


def _show_saved_failure(reason: str, action: str, remaining: int) -> None:
    first_line = reason.removeprefix(outcome.FAILURE_PREFIX).split("\n", 1)[0].strip()
    if len(first_line) > _PREVIEW_REASON_CHARS:
        first_line = first_line[:_PREVIEW_REASON_CHARS] + "…"
    preview = next_action.with_next_action(outcome.FAILURE_PREFIX + first_line, action) + "\n"
    if _utf8_size(preview) <= remaining:
        sys.stderr.write(preview)


def _open_file_path(descriptor: int) -> str:
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        buffer = ctypes.create_unicode_buffer(32768)
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(descriptor))
        if not ctypes.windll.kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0):
            raise ctypes.WinError()
        return buffer.value
    import fcntl

    if (get_path := getattr(fcntl, "F_GETPATH", None)) is not None:
        return os.fsdecode(fcntl.fcntl(descriptor, get_path, bytes(1024)).split(b"\0", 1)[0])
    return os.readlink(f"/proc/self/fd/{descriptor}")


def _streams_in_full(stream: TextIO) -> bool:
    """Claude Codeは標準出力と標準エラーを`tasks/<ID>.output`で受けて会話へ渡すため、そこへ書く時だけ保存先の案
    内に替える。
    送り先を確かめられない通常ファイルは、会話への長い出力を防ぐため受け皿として扱う。
    CodexとAntigravityでは会話への出力もパイプのため、同じ方法では送り先を区別できない。
    pyfltr: allow-comment(判断の理由)
    """
    if not delegated_session.is_claude_shell(os.environ):
        return False
    try:
        descriptor = stream.fileno()
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return True
        return _CLAUDE_OUTPUT_FILE.search(_open_file_path(descriptor).replace("\\", "/")) is None
    except OSError, ValueError:
        return False


@contextlib.contextmanager
def auto_save(
    create_directory: Callable[[], pathlib.Path],
    *,
    after_save: Callable[[pathlib.Path, int], None] | None = None,
    force_stdout: bool = False,
    save_when: Callable[[str], bool] | None = None,
    direct_stdout: bool = False,
    discard_directory: Callable[[pathlib.Path], None] | None = None,
) -> Generator[None]:
    stdout_buffer, stderr_buffer = io.StringIO(), io.StringIO()
    stdout_in_full, stderr_in_full = _streams_in_full(sys.stdout), _streams_in_full(sys.stderr)
    force_stdout = force_stdout and not stdout_in_full
    saved: pathlib.Path | None = None
    stdout_stream: TextIO = stdout_buffer
    direct: _CountingStream | None = None
    failed = False
    failure: tuple[str, str] | None = None

    def record_failure(reason: str, action: str) -> None:
        nonlocal failure
        if sys.stderr is stderr_buffer:
            failure = (reason, action)

    if force_stdout:
        try:
            saved = (create_directory() / "output.txt").resolve()
            stdout_stream = saved.open("x", encoding="utf-8", newline="", buffering=1)
        except Exception as error:  # noqa: BLE001  # 未受領の結果を消費する前に停止する
            outcome.report_failure(
                f"出力保存の準備に失敗したため呼び出しを開始しない: {error}",
                next_action=for_error(error, hint="出力の保存先はmanaged-temp"),
            )
            raise SystemExit(1) from error
    elif direct_stdout:
        direct = _CountingStream(sys.stdout)
        stdout_stream = typing.cast(TextIO, direct)
    try:
        with (
            _progress_delivery(),
            contextlib.redirect_stdout(stdout_stream),
            contextlib.redirect_stderr(stderr_buffer),
            next_action.recording_stderr_failures(record_failure),
        ):
            yield
    except SystemExit as error:
        failed = error.code not in (None, 0)
        raise
    except BaseException:
        failed = True
        raise
    finally:
        stderr_text = stderr_buffer.getvalue()
        stdout_size = 0
        limit = auto_save_threshold_bytes()
        stderr_size = 0 if stderr_in_full else _utf8_size(stderr_text)
        if saved is not None:
            save_stderr = _utf8_size(stderr_text) > limit
            empty = stdout_stream.tell() == 0
            stdout_stream.close()
            if failed and empty:
                _discard_unused(saved, discard_directory)
            else:
                remaining = _report_saved(saved)
                stdout_size = limit - remaining
                if not save_stderr:
                    remaining -= stderr_size
                with _preview(remaining):
                    if failed:
                        stdout_size += _report_error_events(saved)
                    elif after_save is not None:
                        after_save(saved, remaining)
        elif direct is not None:
            direct.flush()
            stdout_size = direct.size
            save_stderr = bool(stderr_text) and stdout_size + _utf8_size(stderr_text) > limit
        else:
            stdout_text = stdout_buffer.getvalue()
            save_stdout, save_stderr = _streams_to_save(0 if stdout_in_full else _utf8_size(stdout_text), stderr_size, limit)
            if not (save_stdout or stdout_in_full or failed) and save_when is not None:
                save_stdout = save_when(stdout_text)
            stdout_size = _emit(
                stdout_text,
                create_directory,
                stderr=False,
                save=save_stdout,
                after_save=after_save,
                reserved=0 if save_stderr else stderr_size,
            )

        def report_failure(_path: pathlib.Path, remaining: int) -> None:
            if failed and failure is not None:
                _show_saved_failure(*failure, remaining - stdout_size)

        _emit(stderr_text, create_directory, stderr=True, save=save_stderr, after_save=report_failure)
