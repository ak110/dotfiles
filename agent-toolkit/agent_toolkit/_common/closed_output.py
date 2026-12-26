import contextlib
import errno
import os
from collections.abc import Generator


@contextlib.contextmanager
def as_broken_pipe() -> Generator[None]:
    """Windowsは、読み手が閉じたパイプへの書き込みを`EINVAL`で返すことがある。 pyfltr: allow-comment(外部制約)"""
    try:
        yield
    except OSError as error:
        if os.name == "nt" and error.errno == errno.EINVAL:
            raise BrokenPipeError(errno.EPIPE, os.strerror(errno.EPIPE)) from error
        raise
