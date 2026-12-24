"""パイプ・リダイレクト・非PTY起動では制御文字が出力先へそのまま記録・転送されて表示が乱れるため、`isatty`で接続
を判定する。
OSC方式の端末は現在のタイトルを問い合わせる確実な手段がないため空タイトルへ戻し、シェルが次のプロンプト描画で自身のタ
イトルを再設定するのに委ねる。 pyfltr: allow-comment(判断の理由)
"""

import contextlib
import sys
import typing


@contextlib.contextmanager
def console_title(title: str, *, stream: typing.TextIO | None = None) -> typing.Generator[None]:
    out = sys.stderr if stream is None else stream
    if not _isatty(out):
        yield
        return
    if sys.platform == "win32":
        with _windows_console_title(title):
            yield
    else:
        out.write(_osc_set_title(title))
        out.flush()
        try:
            yield
        finally:
            out.write(_osc_set_title(""))
            out.flush()


def set_console_title(title: str, *, stream: typing.TextIO | None = None) -> None:
    out = sys.stderr if stream is None else stream
    if not _isatty(out):
        return
    if sys.platform == "win32":
        _set_windows_console_title(title)
    else:
        out.write(_osc_set_title(title))
        out.flush()


def _isatty(stream: typing.TextIO) -> bool:
    try:
        return stream.isatty()
    except AttributeError, ValueError:
        return False


def _osc_set_title(title: str) -> str:
    return f"\033]2;{title}\a"


_WINDOWS_TITLE_BUFFER_LEN = 1024


def _windows_kernel32() -> typing.Any:
    import ctypes  # noqa: PLC0415

    return getattr(ctypes, "windll").kernel32  # noqa: B009


def _set_windows_console_title(title: str) -> None:
    _windows_kernel32().SetConsoleTitleW(title)


@contextlib.contextmanager
def _windows_console_title(title: str) -> typing.Generator[None]:
    import ctypes  # noqa: PLC0415

    kernel32 = _windows_kernel32()
    buffer = ctypes.create_unicode_buffer(_WINDOWS_TITLE_BUFFER_LEN)
    kernel32.GetConsoleTitleW(buffer, len(buffer))
    original = buffer.value
    kernel32.SetConsoleTitleW(title)
    try:
        yield
    finally:
        kernel32.SetConsoleTitleW(original)
