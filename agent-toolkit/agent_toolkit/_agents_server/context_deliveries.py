"""記録がないときは送る側へ倒す。
案内の欠落は委譲先が資料を解決できなくなり、重複より害が大きい。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import hashlib
from typing import Literal

Source = Literal["server", "reload"]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclasses.dataclass(frozen=True)
class ContextPrefix:
    source: Source
    text: str
    recorded: str | None

    def apply(self, body: str) -> str:
        return self.text + "\n\n" + body if self.text else body


class ContextDeliveries:
    def __init__(self, digests: tuple[tuple[str, str], ...] = ()) -> None:
        self._digests: dict[str, str] = dict(digests)

    def prefix(self, source: Source, text: str, *, recorded: str | None = None, required: bool = False) -> ContextPrefix:
        record = text if recorded is None else recorded
        if required or self._digests.get(source) != _digest(record):
            return ContextPrefix(source, text, record)
        return ContextPrefix(source, "", None)

    def record(self, prefix: ContextPrefix) -> None:
        if prefix.recorded is not None:
            self._digests[prefix.source] = _digest(prefix.recorded)

    def forget(self) -> None:
        self._digests.clear()

    def snapshot(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self._digests.items()))
