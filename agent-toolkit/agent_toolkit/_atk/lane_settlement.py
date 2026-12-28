from __future__ import annotations

import pathlib
import re
from collections.abc import Callable, Collection, Sequence
from typing import Literal

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.outcome import report_warning
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_REJECTED

type Disposition = Literal["adopted", "rejected", "partial"]

_ANNOTATED = re.compile(r"([0-9]{8}-[0-9]{6}-[0-9]{3}\.md)（[^（）]+）")

RECORD_PARTIAL = "途中成果として送って処理を続けるWIは、次の本文を`atk wi edit <WI> --append --body-file <原稿>`で保存する。"
FIND_MISSING = (
    "ファイルなしのWIは、`atk wi pull`で取得する。"
    "それでも見つからなければ、トレーラーのファイル名の誤記を訂正して取り込みからやり直す。"
)


def disposition(
    state: str,
    text: str,
    *,
    planned: Disposition | None = None,
    recorded: Callable[[set[str]], bool] | None = None,
) -> Disposition | None:
    if state == WI_STATE_ADOPTED:
        return WI_STATE_ADOPTED
    if state == WI_STATE_REJECTED:
        return WI_STATE_REJECTED
    if planned is not None:
        return planned
    return "partial" if recorded is not None and (heads := partial_record.heads(text)) and recorded(heads) else None


def covered(work: pathlib.Path, commits: Collection[str], heads: Collection[str]) -> bool:
    if not heads:
        return False
    rest = lane_records.git(work, "rev-list", "--ignore-missing", *sorted(commits), *(f"^{head}" for head in sorted(heads)))
    return set(commits).isdisjoint(rest.splitlines())


def wi_commits(
    work: pathlib.Path, base: str, candidate: str, published: Sequence[str] = (), *, warn: bool = False
) -> dict[str, set[str]]:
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
    annotated: set[str] = set()
    for oid, trailers in zip(fields, fields, strict=True):
        for wi in filter(None, trailers.splitlines()):
            if match := _ANNOTATED.fullmatch(wi):
                wi = match[1]
                annotated.add(wi)
            result.setdefault(wi, set()).add(oid)
    for wi in sorted(annotated) if warn else ():
        report_warning(
            f"WI: トレーラーの全角括弧の注記は規範外です。注記を除いた {wi} で公開前の照合を行います。",
            next_action="次のコミットではWI: にファイル名だけを書き、注記は本文に書いてください。",
        )
    return result
