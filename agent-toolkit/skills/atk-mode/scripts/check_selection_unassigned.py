from __future__ import annotations

import json
import pathlib
import re
from typing import cast

from agent_toolkit._atk.wi import listing, priority
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_TYPE_AWI
from agent_toolkit._common.frontmatter import parse_frontmatter
from agent_toolkit._plan import locations, selection
from check_selection_loading import load_selection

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


def show(selection_path: pathlib.Path, worktree: pathlib.Path, records: list[pathlib.Path]) -> None:
    if not selection_path.is_absolute() or not worktree.is_absolute():
        raise ValueError("選定原本と対象worktreeは絶対パスで指定する")
    document = load_selection(selection_path, allow_empty=True)
    rows = cast(list[dict[str, str]], selection.decisions(document))
    notes = locations.private_notes_root()
    if not notes.is_dir():
        raise ValueError(f"WIキューを確認できない: {notes}")
    target = listing.selection_target(worktree)
    snapshot = listing.configured_repo_snapshot(notes, (target,))[0]
    scoped = {path.name for path, _repo, _text, _state, kind in snapshot.entries if kind is not None}
    selected = {row[selection.WI_KEY] for row in rows}
    outside = selected - scoped
    if outside:
        details = f": {', '.join(sorted(outside)[:5])}（{len(outside)}件）"
        raise ValueError(f"選定原本の対象・系統を現行キューと照合できない{details}")
    assigned = {row[selection.WI_KEY] for row in rows if selection.LANE_ID.fullmatch(row[selection.LANE_KEY])}
    ready = snapshot.readiness.ready
    references = _references(records)
    candidates = {}
    for path, _repo, text, state, kind in snapshot.entries:
        name = path.name
        if state != WI_STATE_INBOX or kind != WI_TYPE_AWI or name not in ready or name in assigned:
            continue
        parsed = parse_frontmatter(text)
        if parsed is None:
            continue
        meta = parsed[0]
        if meta.get("source") == "implement" and meta.get("merge_branch"):
            continue
        candidates[name] = priority.priority_of(meta)
    ordered = sorted(candidates, key=lambda name: (candidates[name] != priority.URGENT, name))
    result = {
        "target_repo": target.repo_id,
        "target_branch": target.branch,
        "selection_file": str(selection_path),
        "unassigned": [
            {"wi": name, "priority": candidates[name], "deferral_records": references.get(name, [])} for name in ordered
        ],
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
