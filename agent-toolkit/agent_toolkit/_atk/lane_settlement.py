"""WI 1件の処置の区分と、commitの`WI:`の行が示すWI。統合と公開が同じ定義を使う。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
from collections.abc import Callable, Sequence
from typing import Literal

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_REJECTED

type Disposition = Literal["adopted", "rejected", "partial"]


def disposition(
    state: str,
    text: str,
    *,
    planned: Disposition | None = None,
    recorded: Callable[[set[str]], bool] | None = None,
) -> Disposition | None:
    """統合と公開で使う、WI 1件の処置の区分を返す。未処置ならNoneを返す。  pyfltr: allow-comment

    統合の前は採否も途中成果の記録もまだ実行していないため、これから行う処置を`planned`で渡す。
    `recorded`は、途中成果の統合記録が示すcommitが調べる範囲を含むかを返す。範囲は統合と公開で違うため、呼び出し側が決める。
    """
    if state == WI_STATE_ADOPTED:
        return WI_STATE_ADOPTED
    if state == WI_STATE_REJECTED:
        return WI_STATE_REJECTED
    if planned is not None:
        return planned
    return "partial" if recorded is not None and (heads := partial_record.heads(text)) and recorded(heads) else None


def wi_commits(work: pathlib.Path, base: str, candidate: str, published: Sequence[str] = ()) -> dict[str, set[str]]:
    log = lane_records.git(
        work,
        "log",
        "-z",
        "--format=%H%x00%(trailers:key=WI,valueonly)",
        f"{base}..{candidate}",
        *(f"^{head}" for head in published),
    )
    fields = iter(log.removesuffix("\0").split("\0")) if log else iter(())
    result: dict[str, set[str]] = {}
    for oid, trailers in zip(fields, fields, strict=True):
        for wi in filter(None, trailers.splitlines()):
            result.setdefault(wi, set()).add(oid)
    return result
