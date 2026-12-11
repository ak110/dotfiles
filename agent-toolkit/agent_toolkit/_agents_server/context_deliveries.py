"""委譲先の会話へ送った配布物の案内を記録し、同じ内容を入力のたびに前置しないようにする。

案内は会話の履歴に残るため、送るのは最初の入力、本文が変わったとき、圧縮の後に限る。
記録がないときは送る側へ倒す。案内の欠落は委譲先が資料を解決できなくなり、重複より害が大きい。
pyfltr: allow-comment
"""

from __future__ import annotations

import dataclasses
import hashlib
from typing import Literal

# `server`はmanagerが前置する案内、`reload`はClaudeの再読込で差し替える案内。  pyfltr: allow-comment
# 来源ごとに記録し、一方の記録が他方を上書きして毎回送り直す往復を起こさない。  pyfltr: allow-comment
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
    """1つの会話へ来源ごとに最後に送った案内のdigest。前置の判定と記録はこの型だけが行う。  pyfltr: allow-comment"""

    def __init__(self, digests: tuple[tuple[str, str], ...] = ()) -> None:
        self._digests: dict[str, str] = dict(digests)

    def prefix(self, source: Source, text: str, *, recorded: str | None = None, required: bool = False) -> ContextPrefix:
        # 開始時だけの追記を含む本文は、継続で送る本文（`recorded`）で記録する。  pyfltr: allow-comment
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
