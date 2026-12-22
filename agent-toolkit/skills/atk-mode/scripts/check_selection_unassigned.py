from __future__ import annotations

import json
import pathlib
import re
import subprocess
from typing import Any, cast

from agent_toolkit._atk import lane_records, outcome
from agent_toolkit._atk.wi import listing
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_STATE_PROCESSING, WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.frontmatter import has_merge_branch
from agent_toolkit._atk.wi.listing_candidates import text_priority
from agent_toolkit._atk.wi.sections import h2_sections
from agent_toolkit._common.frontmatter import parse_frontmatter
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import command as git_command
from agent_toolkit._plan import locations, selection
from check_selection_loading import compact_input, load_selection
from selection_compact import MissingAllocations, partition_existing

_WI = re.compile(r"(?<![\w.-])[0-9]{8}-[0-9]{6}-[0-9]{3}\.md(?![\w.-])")
NEXT_STEP_LABEL = "次の一手:"
_NEXT_STEP_PARTS = ("判定:", "担当:", "契機:")
_WAIT_KEYS = ("depends_on", "cooldown_until", "cooldown_recheck")
_RESULT_HEADING = "処理結果"


def _next_steps(text: str) -> set[str]:
    lines = h2_sections(text).get(_RESULT_HEADING, "").splitlines()
    steps = {line.strip().removeprefix("- ").removeprefix("* ").strip() for line in lines}
    return {line for line in steps if line.startswith(NEXT_STEP_LABEL) and all(part in line for part in _NEXT_STEP_PARTS)}


def _waits(text: str) -> dict[str, object]:
    parsed = parse_frontmatter(text)
    meta = parsed[0] if parsed is not None else {}
    return {key: meta.get(key) for key in _WAIT_KEYS if meta.get(key)}


def _state(text: str) -> object:
    parsed = parse_frontmatter(text)
    return parsed[0].get("state") if parsed is not None else None


def _returned(private_notes: pathlib.Path, commit: str, subject: str, relative: str) -> bool:
    """差し戻しか所有の解放のcommitで、処理中からinboxへ移ったか。

    差し戻しの件名は終了済みの項目の再オープンと共通で、解放の件名は所有を更新しただけの項目も含むため、前後の状態で見分ける。
    pyfltr: allow-comment
    """
    if not subject.startswith(("chore: return ", "chore: release ")):
        return False
    after = _state(_show(private_notes, commit, relative))
    return after == WI_STATE_INBOX and _state(_show(private_notes, f"{commit}^", relative)) == WI_STATE_PROCESSING


def _show(private_notes: pathlib.Path, commit: str, relative: str) -> str:
    result = git_command.run(
        ["show", f"{commit}:{relative}"],
        cwd=private_notes,
        capture_output=True,
        text=True,
        timeout=10.0,
        recover_stale_lock=False,
    )
    return result.stdout if result.returncode == 0 else ""


def unattended_returns(private_notes: pathlib.Path, entries: list[tuple[pathlib.Path, str]]) -> dict[str, str]:
    """処理中から戻った後に、次の一手も外部の待ちも残っていないAWIを、最後の戻りのcommitと共に返す。

    戻りは差し戻し（`return-to-inbox`）と所有者の終了による着手の解放の両方で、private-notesの遷移のcommitから読む。
    本文の経緯の節は添付へ移りうるため使わず、最後の着手の時点の本文と比べて、
    `## 処理結果`の`次の一手:`の行と待ちの手段（依存・冷却期限・再確認）のどちらかが増えたかで確かめる。
    pyfltr: allow-comment
    """
    if not entries:
        return {}
    relative = {path.name: path.relative_to(private_notes).as_posix() for path, _text in entries}
    result = git_command.run(
        ["log", "--format=%x1e%H%x00%s", "--name-only", "-z", "HEAD", "--", *relative.values()],
        cwd=private_notes,
        capture_output=True,
        text=True,
        timeout=20.0,
        recover_stale_lock=False,
    )
    if result.returncode:
        raise ValueError(f"private-notesの遷移の履歴を読めず、戻りの後の次の一手を確かめられない: {result.stderr.strip()}")
    events: dict[str, list[tuple[str, str]]] = {}
    for block in result.stdout.split("\x1e")[1:]:
        header, _, files = block.partition("\n")
        commit, _, subject = header.strip("\0").partition("\0")
        for raw in files.strip("\n\0").split("\0"):
            name = pathlib.PurePosixPath(raw).name
            if name in relative:
                events.setdefault(name, []).append((commit, subject))
    found: dict[str, str] = {}
    for path, text in entries:
        name = path.name
        returned: str | None = None
        started: str | None = None
        for commit, subject in events.get(name, []):
            if returned is None:
                if _returned(private_notes, commit, subject, relative[name]):
                    returned = commit
            elif subject.startswith("chore: start processing "):
                started = commit
                break
        if returned is None:
            continue
        before = _show(private_notes, started, relative[name]) if started else ""
        if _next_steps(text) - _next_steps(before):
            continue
        waits = _waits(text)
        if waits and waits != _waits(before):
            continue
        found[name] = returned[:12]
    return found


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
        _mark_unattended(notes, snapshot, candidates)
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
    elif returned := candidate.get("unattended_return"):
        row["unattended_return"] = returned
        row["next_action"] = _UNATTENDED_ACTION
    return row


_UNATTENDED_ACTION = (
    f"処理中から戻った後に`## 処理結果`の`{NEXT_STEP_LABEL}`の行も待ちの手段もない。"
    "既存の報告と判断から失敗した案と異なる次の一手（なければ切り分け）・判定・担当・契機を決めて記録し、今できるなら割り当てる"
)


def _mark_unattended(
    private_notes: pathlib.Path, snapshot: listing.RepositorySnapshot, candidates: list[dict[str, Any]]
) -> dict[str, str]:
    names = {row["filename"] for row in candidates if row["type"] == WI_TYPE_AWI}
    entries = [(path, text) for path, _repo, text, _state, _kind in snapshot.candidates if path.name in names]
    found = unattended_returns(private_notes, entries)
    for row in candidates:
        if row["filename"] in found:
            row["unattended_return"] = found[row["filename"]]
    return found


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
    if not rows:
        return
    try:
        notes = locations.private_notes_root()
        snapshot = listing.selection_snapshot(notes, worktree)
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
    candidates = [
        row for row in _inbox_candidates(existing, snapshot) if row["type"] == WI_TYPE_AWI and row["filename"] not in held
    ]
    ready = {row["filename"] for row in candidates}
    assigned = {row[selection.WI_KEY] for row in rows}
    try:
        unattended = _mark_unattended(notes, snapshot, [row for row in candidates if row["filename"] not in assigned])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        outcome.report_warning(
            f"処理中から戻ったWIの次の一手を照合できない: {error}",
            next_action="private-notesの履歴を確認してから、戻ったWIの次の一手と待ちを照合する",
        )
    else:
        if unattended:
            outcome.report_warning(
                f"処理中から戻った後に次の一手も待ちもない未割当WIがある: {'、'.join(sorted(unattended))}",
                next_action=_UNATTENDED_ACTION,
                source="pick-wi-check-unattended-returns",
            )
    if not new_rows:
        return
    # highは先に、lowは後に選ぶため、登録の古い順の見送りに数えない。  # pyfltr: allow-comment
    marked: dict[str, set[str]] = {"high": set(), "normal": set(), "low": set()}
    for path, _repo, text, _state, kind in snapshot.candidates:
        marked[text_priority(text, kind)].add(path.name)
    starts: dict[str, str] = {}
    for row in new_rows:
        name, lane = row[selection.WI_KEY], row[selection.LANE_KEY]
        if name in ready and name not in marked["high"]:
            starts.setdefault(lane, name)
    if not starts:
        return
    reasons = cast(dict[str, list[str]], addition.get(selection.OLDER_DEFERRALS_KEY, {}))
    waiting = cast(dict[str, object], addition.get("公開待ち", {}))
    unselected = ready - assigned - marked["low"] - reasons.keys() - waiting.keys()
    skipped = sorted(name for name in unselected if name < max(starts.values()))
    if skipped:
        outcome.report_warning(
            f"新設レーンの起点より古い着手可能な未割当WIに見送り理由がない: {'、'.join(skipped)}",
            next_action=f"最古の未割当WIから選ぶか、判断入力の「{selection.OLDER_DEFERRALS_KEY}」にWI名と理由を記録する",
            source="pick-wi-check-older-deferrals",
        )
