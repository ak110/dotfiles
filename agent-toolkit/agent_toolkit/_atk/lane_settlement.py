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
