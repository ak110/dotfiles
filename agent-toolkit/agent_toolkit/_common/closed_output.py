import errno
import io
import os
import sys
import typing


class _Output(io.FileIO):
    @typing.override
    def write(self, data: typing.Any, /) -> int:
        """Windowsは、読み手が閉じたパイプへの書き込みを`EINVAL`で返すことがある。 pyfltr: allow-comment(外部制約)"""
        try:
            return super().write(data)
        except OSError as error:
            if error.errno == errno.EINVAL:
                raise BrokenPipeError(errno.EPIPE, os.strerror(errno.EPIPE)) from error
            raise


def reopen_stdout_for_closed_reader() -> None:
    stdout = sys.stdout
    if sys.platform != "win32" or not isinstance(stdout, io.TextIOWrapper):
        return
    raw = getattr(stdout.buffer, "raw", stdout.buffer)
    if not isinstance(raw, io.FileIO):
        return
    stdout.flush()
    output = _Output(raw.fileno(), "wb", closefd=False)
    sys.stdout = io.TextIOWrapper(
        typing.cast(typing.BinaryIO, output) if raw is stdout.buffer else io.BufferedWriter(output),
        encoding=stdout.encoding,
        errors=stdout.errors,
        line_buffering=stdout.line_buffering,
        write_through=stdout.write_through,
    )
