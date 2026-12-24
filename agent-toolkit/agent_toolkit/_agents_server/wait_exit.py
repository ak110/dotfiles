"""`atk agents wait`のすべての終了コードと、`--help`へ載せるその意味。  pyfltr: allow-comment"""

from __future__ import annotations

import enum


class WaitExit(enum.IntEnum):
    COLLECTED = 0
    UNEXPECTED = 1
    USAGE = 2
    TIMEOUT = 3
    ROOT_UNRESOLVED = 4
    INVALID_SESSION_ID = 5
    RESULT_UNREADABLE = 6
    PRECEDING_WAIT = 8
    REGISTRY_UNREADABLE = 9
    ABSENT = 10
    BODY_FILE_UNWRITABLE = 11


_MEANINGS: dict[WaitExit, str] = {
    WaitExit.COLLECTED: (
        "終了時の結果・通知を回収した（オーケストレーターの信号を受けた場合を含む）か、"
        "満員で断られた担当を始められる空きができた。"
    ),
    WaitExit.UNEXPECTED: "想定外の例外で終わった。標準エラーの診断を確かめる。",
    WaitExit.USAGE: "引数が不正。",
    WaitExit.TIMEOUT: "待機上限までに終了も空きもなかった。同じコマンドを再発行する。",
    WaitExit.ROOT_UNRESOLVED: "待機ルートか書込主体を解決できないか、ルートsessionとの対応を確認できない。",
    WaitExit.INVALID_SESSION_ID: "保持状態に形式が不正なsession_idがある。",
    WaitExit.RESULT_UNREADABLE: "結果ファイルを読めない。結果は待ち行列に残る。",
    WaitExit.PRECEDING_WAIT: "同じ書込主体の先行する待機が待機上限までロックを持ち続けた。",
    WaitExit.REGISTRY_UNREADABLE: "待機対象登録簿を読めない。",
    WaitExit.ABSENT: "待機対象が無く、満員で断られた起動もない。同じコマンドを再発行せず、委譲元の応答を確かめる。",
    WaitExit.BODY_FILE_UNWRITABLE: "結果本文のファイルを書けない。結果は待ち行列に残り、原因の解消後の再発行で受け取れる。",
}


def help_section() -> str:
    lines = (f"  {code.value:>2}  {_MEANINGS[code]}" for code in WaitExit)
    return "終了コード:\n" + "\n".join(lines)
