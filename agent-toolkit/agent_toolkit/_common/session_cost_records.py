from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from agent_toolkit._common import session_cost
from agent_toolkit._common import session_record_paths as record_paths
from agent_toolkit._common.session_family import (
    _collect_records,
    _CollectedRecord,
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


def legacy_payg_ledger(engine: str, path: Path, entries: list[dict[str, Any]]) -> session_cost.ChargeLedger:
    family, _ = _collect_records(str(path), [_Record(line, "", entry) for line, entry in enumerate(entries, 1)], main_only=True)
    return session_cost.legacy_record_ledger(_cost_record(family[0], engine))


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
    """全ての子孫を解決し、全行を解析できたか。  pyfltr: allow-comment"""
    reusable: bool
    """結果が家族の記録の内容だけで決まり、記録が変わらない間は再利用できるか。  pyfltr: allow-comment

    解析できない行や読み残した範囲による不完全は再利用できるが、未解決の子孫による不完全は記録の外の変化で変わるため再利用できない。
    """
    prices: str = ""
    """補った公開の単価の識別子。補う単価がなければ空にする。  pyfltr: allow-comment"""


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
) -> DetailCost:

    locator = record_paths.RecordLocator(claude_home=claude_home, codex_home=codex_home, state_root=state_root)

    def resolve(session_id: str) -> tuple[Path, _Runtime] | None:
        found = locator.find(session_id)
        if found is None or len(found.paths) != 1:
            return None
        return found.paths[0], cast(_Runtime, found.engine)

    family, unresolved = _collect_records(
        str(path),
        [_Record(line, "", entry) for line, entry in enumerate(entries, 1)],
        main_only=not include_descendants,
        session_resolver=resolve,
        record_loader=record_loader,
    )
    records = [_cost_record(item, engine if index == 0 else "unknown") for index, item in enumerate(family)]
    complete = not unresolved and broken_lines == 0
    return DetailCost(
        session_cost.estimate_family(records, incomplete=not complete),
        tuple(item.path for item in family),
        complete,
        not unresolved,
    )
