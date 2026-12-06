from __future__ import annotations

import json
import pathlib
import re
from typing import Any, cast

from agent_toolkit._atk.wi import listing, priority
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.frontmatter import has_merge_branch
from agent_toolkit._common.frontmatter import parse_frontmatter
from agent_toolkit._plan import locations, selection
from check_selection_loading import compact_input, load_selection
from selection_compact import MissingAllocations, partition_existing

_WI = re.compile(r"(?<![\w.-])[0-9]{8}-[0-9]{6}-[0-9]{3}\.md(?![\w.-])")


def _references(records: list[pathlib.Path]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in records:
        if not path.is_absolute():
            raise ValueError(f"配分延期の記録は絶対パスで指定する: {path}")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for name in sorted(set(_WI.findall(line))):
                found.setdefault(name, []).append(f"{path}:{number}")
    return found


def show(
    selection_path: pathlib.Path,
    worktree: pathlib.Path,
    records: list[pathlib.Path],
    *,
    judgment: str | None = None,
    names: set[str] | None = None,
    candidate_file: pathlib.Path | None = None,
) -> None:
    if not selection_path.is_absolute() or not worktree.is_absolute():
        raise ValueError("選定原本と対象worktreeは絶対パスで指定する")
    document = load_selection(selection_path, allow_empty=True)
    rows = cast(list[dict[str, str]], selection.decisions(document))
    target = listing.selection_target(worktree)
    if judgment is None:
        notes = locations.private_notes_root()
        if not notes.is_dir():
            raise ValueError(f"WIキューを確認できない: {notes}")
        snapshot = listing.configured_repo_snapshot(notes, (target,))[0]
        scoped = {path.name for path, _repo, _text, _state, kind in snapshot.entries if kind is not None}
        selected = {row[selection.WI_KEY] for row in rows}
        if outside := selected - scoped:
            details = f": {', '.join(sorted(outside)[:5])}（{len(outside)}件）"
            raise ValueError(f"選定原本の対象・系統を現行キューと照合できない{details}")
        candidates = _inbox_candidates(document, snapshot)
    else:
        candidates = _addition_gaps(judgment, worktree, document, names, candidate_file)
    references = _references(records)
    candidates.sort(key=lambda row: (priority.priority_of(row) != priority.URGENT, row["filename"]))
    result = {
        "target_repo": target.repo_id,
        "target_branch": target.branch,
        "selection_file": str(selection_path),
        "unassigned": [_row(row, references) for row in candidates],
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


def _row(candidate: dict[str, Any], references: dict[str, list[str]]) -> dict[str, object]:
    name = candidate["filename"]
    kind = candidate.get("type", WI_TYPE_AWI)
    row: dict[str, object] = {
        "wi": name,
        "type": kind,
        "priority": priority.priority_of(candidate),
        "deferral_records": references.get(name, []),
    }
    if kind == WI_TYPE_UWI:
        row["next_action"] = "回答の担当と反映状況を確認し、回答済みUWIの取り込み手順で処置する"
    return row


def _addition_gaps(
    judgment: str,
    worktree: pathlib.Path,
    document: dict[str, object],
    names: set[str] | None,
    candidate_file: pathlib.Path | None,
) -> list[dict[str, Any]]:
    if selection.LANE_ORDER_KEY not in document:
        raise ValueError("追加前の照合は現形式の選定原本を指定する")
    try:
        compact_input(judgment, worktree, existing=document, names=names, candidate_file=candidate_file)
    except MissingAllocations as error:
        return error.candidates
    return []


def _inbox_candidates(document: dict[str, object], snapshot: listing.RepositorySnapshot) -> list[dict[str, Any]]:
    assigned, integrated, handed_off = partition_existing(document)
    handled = assigned.keys() | integrated | handed_off
    ready = snapshot.readiness.ready
    candidates: list[dict[str, Any]] = []
    for path, _repo, text, state, kind in snapshot.candidates:
        name = path.name
        if state != WI_STATE_INBOX or kind not in {WI_TYPE_AWI, WI_TYPE_UWI} or name not in ready or name in handled:
            continue
        parsed = parse_frontmatter(text)
        if parsed is None:
            continue
        meta = parsed[0]
        if kind == WI_TYPE_AWI and has_merge_branch(meta):
            continue
        candidates.append({"filename": name, "type": kind, "priority": priority.priority_of(meta)})
    return candidates
