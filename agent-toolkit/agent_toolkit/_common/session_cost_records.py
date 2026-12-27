from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from agent_toolkit._common import launch_tree, session_cost
from agent_toolkit._common import session_record_paths as record_paths
from agent_toolkit._common.session_family import (
    _collect_records,
    _CollectedRecord,
    _conversation_id,
    _load_records_checked,
    _Record,
    _RecordLoad,
    _Runtime,
)


def _cost_record(item: _CollectedRecord, fallback_engine: str) -> session_cost.CostRecord:
    return session_cost.CostRecord(
        item.record_id,
        item.runtime or fallback_engine,
        [record.entry for record in item.records],
        item.role,
        item.source_record,
    )


def estimate_detail_cost(
    engine: str,
    path: Path,
    entries: list[dict[str, Any]],
    *,
    include_descendants: bool,
    claude_home: Path | None = None,
    codex_home: Path | None = None,
    state_root: Path | None = None,
    broken_lines: int = 0,
) -> session_cost.FamilyCost:
    return estimate_detail_family(
        engine,
        path,
        entries,
        include_descendants=include_descendants,
        claude_home=claude_home,
        codex_home=codex_home,
        state_root=state_root,
        broken_lines=broken_lines,
    ).cost


@dataclasses.dataclass(frozen=True)
class DetailCost:
    cost: session_cost.FamilyCost
    members: tuple[Path, ...]
    complete: bool
    reusable: bool
    conversations: tuple[str, ...] = ()
    launched: tuple[str, ...] | None = None
    """`conversations`が起動した会話。DBの親子は記録の更新なしに変わるため、費用の保存を使う前に照合する。
    pyfltr: allow-comment(判断の理由)
    """
    prices: str = ""


def estimate_detail_family(
    engine: str,
    path: Path,
    entries: list[dict[str, Any]],
    *,
    include_descendants: bool,
    claude_home: Path | None = None,
    codex_home: Path | None = None,
    state_root: Path | None = None,
    broken_lines: int = 0,
    record_loader: Callable[[str], _RecordLoad] = _load_records_checked,
    located: dict[str, tuple[Path, _Runtime]] | None = None,
) -> DetailCost:
    """`located`は、同じ保存先の家族を続けて計算する呼び出し元が持つ、会話と記録の対応である。

    記録が1行増えるたびに計算し直すため、変わらない子孫の所在を毎回列挙すると、記録の総数に比例してCPUを使い続ける。
    pyfltr: allow-comment(判断の理由)
    """
    locator = record_paths.RecordLocator(claude_home=claude_home, codex_home=codex_home, state_root=state_root)
    known = {} if located is None else located

    def resolve(session_id: str) -> tuple[Path, _Runtime] | None:
        # Codexはアーカイブで記録を移すため、元の場所になければ探し直す。 pyfltr: allow-comment(外部制約)
        if (place := known.get(session_id)) is not None and place[0].is_file():
            return place
        found = locator.find(session_id)
        if found is None or len(found.paths) != 1:
            known.pop(session_id, None)
            return None
        known[session_id] = found.paths[0], cast(_Runtime, found.engine)
        return known[session_id]

    # 集めた後に読むと、集める間に増えた子を含まない額が、含む額として保存される。 pyfltr: allow-comment(判断の理由)
    tree = launch_tree.current(state_root) if include_descendants else None
    family, unresolved = _collect_records(
        str(path),
        [_Record(line, "", entry) for line, entry in enumerate(entries, 1)],
        main_only=not include_descendants,
        session_resolver=resolve,
        record_loader=record_loader,
        state_root=state_root,
    )
    conversations = tuple(dict.fromkeys(map(_conversation_id, family)))
    records = [_cost_record(item, engine if index == 0 else "unknown") for index, item in enumerate(family)]
    complete = not unresolved and broken_lines == 0 and not any(item.gaps for item in family)
    return DetailCost(
        session_cost.estimate_family(records, incomplete=not complete),
        tuple(item.path for item in family),
        complete,
        not any(launch_tree.may_resolve(item.record_id) for item in unresolved if item.kind == "unresolved-record"),
        conversations if include_descendants else (),
        launch_tree.launched_conversations(tree, conversations),
    )
