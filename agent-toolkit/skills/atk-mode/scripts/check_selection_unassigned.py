from __future__ import annotations

import json
import pathlib
import re
import subprocess
from typing import Any, cast

from agent_toolkit._atk import lane_records, outcome
from agent_toolkit._atk.wi import listing
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.frontmatter import has_merge_branch
from agent_toolkit._common.frontmatter import parse_frontmatter
from agent_toolkit._common.next_action import ActionableError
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
    candidates.sort(key=lambda row: row["filename"])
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
        candidates.append({"filename": name, "type": kind})
    return candidates


def warn_older_deferrals(worktree: pathlib.Path, existing: dict[str, object], addition: dict[str, object]) -> None:
    placed, _integrated, _handed_off = partition_existing(existing)
    existing_lanes = set(placed.values())
    rows = cast(list[dict[str, str]], selection.decisions(addition) or [])
    new_rows = [row for row in rows if row[selection.LANE_KEY] not in existing_lanes | {"なし"}]
    if not new_rows:
        return
    try:
        snapshot = listing.selection_snapshot(locations.private_notes_root(), worktree)
        held: set[str] = set()
        for resource in lane_records.list_resources()["records"]:
            record = resource["record"]
            if record.get("common_dir") != str(snapshot.repository.common_dir) or lane_records.recovered(record):
                continue
            if snapshot.repository.branch is not None and record.get("base_branch") != snapshot.repository.branch:
                continue
            allocation = lane_records.allocation(record)
            held.update(set(allocation["lane_wis"]) - set(allocation["processed_wis"]))
    except (OSError, ValueError, ActionableError, subprocess.TimeoutExpired) as error:
        outcome.report_warning(
            f"古い候補の見送りを現在のキューと照合できない: {error}",
            next_action="対象worktreeとWIキューを確認してから古い候補の見送りを照合する",
        )
        return
    ready = {row["filename"] for row in _inbox_candidates(existing, snapshot) if row["type"] == WI_TYPE_AWI} - held
    starts: dict[str, str] = {}
    for row in new_rows:
        name, lane = row[selection.WI_KEY], row[selection.LANE_KEY]
        if name in ready:
            starts.setdefault(lane, name)
    if not starts:
        return
    reasons = cast(dict[str, list[str]], addition.get(selection.OLDER_DEFERRALS_KEY, {}))
    assigned = {row[selection.WI_KEY] for row in rows}
    waiting = cast(dict[str, object], addition.get("公開待ち", {}))
    skipped = sorted(name for name in ready - assigned - reasons.keys() - waiting.keys() if name < max(starts.values()))
    if skipped:
        outcome.report_warning(
            f"新設レーンの起点より古い着手可能な未割当WIに見送り理由がない: {'、'.join(skipped)}",
            next_action=f"最古の未割当WIから選ぶか、判断入力の「{selection.OLDER_DEFERRALS_KEY}」にWI名と理由を記録する",
            source="pick-wi-check-older-deferrals",
        )
