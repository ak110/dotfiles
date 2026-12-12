"""同じbatch内で`atk run-script session-review-prepare`が使う資源の有効範囲。  pyfltr: allow-comment"""

import contextlib
import contextvars
from collections.abc import Generator

resources: contextvars.ContextVar[contextlib.ExitStack | None] = contextvars.ContextVar(
    "session_review_preparation", default=None
)


class LedgerSaveError(OSError):
    """集約していた管理表を確定できなかった。  pyfltr: allow-comment"""


@contextlib.contextmanager
def batch() -> Generator[None]:
    with contextlib.ExitStack() as stack:
        token = resources.set(stack)
        try:
            yield
        finally:
            resources.reset(token)
