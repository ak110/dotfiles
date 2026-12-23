"""Claude Codeが圧縮で残した行を、境界の後へ書き直した行の判定。

会話の記録を読む処理はすべてここで判定し、同じ依頼や操作を2回と数えない。
書き直した行は、`uuid`が新しくなり、`copyOf`に元の行の`uuid`を持つ。
会話を分岐した記録は圧縮の境界から始まり、元の行を含まないことがある。
入力を失わないため、元の行が同じ記録の前にある時だけ書き直した行とみなし、`copyOf`がない行は残す。
費用と使用量だけは、元の行がなくても`original_id`で除く。
書き直した応答の行は、元の行と同じ`message.id`を持ちながら使用量が0になり、後の行を採ると元の使用量が消えるため。

pyfltr: allow-comment
"""

import os
import re
import typing

_BLOCK_BYTES = 1 << 20


def original_id(entry: dict[str, typing.Any]) -> str | None:
    value = entry.get("copyOf")
    return value if isinstance(value, str) and value else None


class RowHistory:
    """記録の行を先頭から順に受け取り、書き直した行かを答える。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self._identifiers: set[str] = set()

    def repeats(self, entry: dict[str, typing.Any]) -> bool:
        if isinstance(identifier := entry.get("uuid"), str):
            self._identifiers.add(identifier)
        return original_id(entry) in self._identifiers


def recorded_before(path: str | os.PathLike[str], entry: dict[str, typing.Any], end: int | None = None) -> bool:
    """記録を途中や末尾から読む処理のために、元の行が`end`のバイト位置（省略時は末尾）より前にあるかを返す。

    元の行は境界の直前にあるため、後ろから探す。

    pyfltr: allow-comment
    """
    if (identifier := original_id(entry)) is None:
        return False
    pattern = re.compile(rb'"uuid":\s?"' + re.escape(identifier.encode()) + b'"')
    with open(path, "rb") as stream:
        position = stream.seek(0, os.SEEK_END) if end is None else end
        following = b""
        while position:
            start = max(0, position - _BLOCK_BYTES)
            stream.seek(start)
            block = stream.read(position - start) + following
            if pattern.search(block):
                return True
            following = block[: len(pattern.pattern)]
            position = start
    return False
