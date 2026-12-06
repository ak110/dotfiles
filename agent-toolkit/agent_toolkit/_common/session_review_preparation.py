"""同じbatch内で準備スクリプトが使う資源の有効範囲。"""

import contextlib
import contextvars
from collections.abc import Generator

resources: contextvars.ContextVar[contextlib.ExitStack | None] = contextvars.ContextVar(
    "session_review_preparation", default=None
)


class LedgerSaveError(OSError):
    """集約していた台帳を確定できなかった。"""


@contextlib.contextmanager
def batch() -> Generator[None]:
    with contextlib.ExitStack() as stack:
        token = resources.set(stack)
        try:
            yield
        finally:
            resources.reset(token)
