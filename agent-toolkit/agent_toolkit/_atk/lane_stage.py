"""レーンの登録から今の段階を答える唯一の場所。
終わり方が「その場で取り込む」と「ブランチで渡す」の2つあり、読み手ごとに登録を読むと、片方を知らない表示が残る。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import enum
from typing import Any

from agent_toolkit._atk.wi import assignments, entries
from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING
from agent_toolkit._common import private_notes
lazy from agent_toolkit._atk import lane_merge_queue


class Stage(enum.StrEnum):
    WORKING = "作業中"
    SUBMITTING = "渡している途中"
    SUBMITTED = "渡し済み"
    RETURNED = "マージキューから戻された"
    INTEGRATING = "取り込みの途中"
    INTEGRATED = "取り込み済み"
    SUSPENDED = "中断"
    REMOVED = "作業ツリーを回収済み"


INTEGRATED_STAGES = frozenset({Stage.INTEGRATED, Stage.REMOVED})


def _part(record: dict[str, Any], key: str) -> dict[str, Any]:
    value = record.get(key)
    return value if isinstance(value, dict) else {}


def finalized(record: dict[str, Any]) -> dict[str, Any] | None:
    """最後に終えた取り込みの記録。残りのWIがあるレーンは、その後の作業を続けていることがある。
    pyfltr: allow-comment(判断の理由)
    """
    integration = _part(record, "integration")
    return integration if integration.get("phase") == "finalized" else None


def suspendable(record: dict[str, Any]) -> bool:
    current = assignments.allocation(dict(record))
    return finalized(record) is not None and 0 < len(current["remaining_wis"]) < len(current["lane_wis"])


def handed_over(record: dict[str, Any]) -> bool:
    """残りのWIの全部を最後の受け渡しで手放したか。手放したWIに着手し直したレーンは、作業を続けている。
    pyfltr: allow-comment(判断の理由)
    """
    handoff = _part(record, "handoff")
    unfinished = handoff.get("unfinished", [])
    remaining = set(assignments.allocation(dict(record))["remaining_wis"])
    if not handoff or not remaining <= {*handoff.get("finished", ()), *unfinished}:
        return False
    names = [(name, name) for name in unfinished if name in remaining]
    if not names:
        return True
    found, _ = entries.read_named_entries(private_notes.default_private_notes(), names, target_repo=None)
    return all(state != WI_STATE_PROCESSING for _path, _repo, _text, state, _kind in found)


def returned_entries(record: dict[str, Any]) -> list[entries.EntryRecord]:
    handoff = _part(record, "handoff")
    if not handoff.get("finished"):
        return []
    names = [(name, name) for name in handoff["finished"]]
    found, _ = entries.read_named_entries(private_notes.default_private_notes(), names, target_repo=None)
    return [entry for entry in found if lane_merge_queue.was_returned(entry[2], handoff["merge_branch"], handoff["head"])]


def stage(record: dict[str, Any]) -> Stage:
    if _part(record, "integration") and finalized(record) is None:
        return Stage.INTEGRATING
    current = assignments.allocation(dict(record))
    if current["integrated"]:
        return Stage.REMOVED if "early_removed_head" in record else Stage.INTEGRATED
    if _part(record, "recovery").get("phase") in {"started", "done"}:
        return Stage.SUSPENDED
    if record.get("handoff_pending"):
        return Stage.SUBMITTING
    if handed_over(record):
        returned = {path.name for path, *_ in returned_entries(record)}
        return Stage.RETURNED if returned & set(current["remaining_wis"]) else Stage.SUBMITTED
    return Stage.WORKING
