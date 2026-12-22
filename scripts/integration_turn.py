"""候補のCI全体から統合までを、統合先ごとに1レーンずつ通す順番を記録する。  pyfltr: allow-comment

記録はGit共通ディレクトリに置き、同じ場所の全作業ツリーで共有する（統合する場所は1台だけである）。
列の先頭のレーンが順番を持つ。統合先へ入ったこと、`blocked`の報告、候補の直し、担当の終了は、次のレーンが列を読む時に判定するため、
順番を持つレーンが途中で終わるか、直しと再レビューへ戻っても、返す操作なしで次へ進む。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import pathlib
import time
from collections.abc import Generator
from typing import Any

import verification_records
from agent_toolkit._atk import lane_records, lane_report, lane_workers
from agent_toolkit._common import atomic_file, file_lock
from agent_toolkit._common.process_identity import ProcessIdentity, recorded_processes
from agent_toolkit._git import command as git

_FILE = "integration-turns.json"
_MAX_HISTORY = 200


@dataclasses.dataclass(frozen=True)
class Lane:
    record_path: pathlib.Path
    worktree: pathlib.Path
    base_branch: str
    started: str

    @property
    def target(self) -> str:
        return f"refs/heads/{self.base_branch}"


def current_lane(worktree: pathlib.Path) -> Lane | None:
    """`worktree`がレーンの作業ツリーなら、その登録を返す。  pyfltr: allow-comment"""
    for entry in lane_records.list_resources()["records"]:
        record = entry["record"]
        if record.get("worktree") == str(worktree) and not lane_records.recovered(record):
            return Lane(
                pathlib.Path(entry["record_path"]), worktree, record["base_branch"], str(record.get("lane_started_at", ""))
            )
    return None


def _blocked_after(record_path: pathlib.Path, joined_at: float) -> bool:
    """列に並んだ後の最後の報告が`blocked`かを返す。  pyfltr: allow-comment"""
    names = map(lane_report.parse_report_name, lane_report.reports_directory(record_path).glob("*.json"))
    reports = [(name[1], name[2]) for name in names if name is not None and name[0] == record_path.stem]
    latest = max(reports, default=(0, ""))
    return latest[1] == "blocked" and latest[0] / 1e9 > joined_at


def _fixed_after(worktree: pathlib.Path, head: str) -> bool:
    """`head`の後に、実行レビューを受け直す直しがcommitされたかを返す。  pyfltr: allow-comment

    手編集のない統合先の取り込みと、取り込みに伴うスキルの`verified-digest`の更新は、レビューを受け直さないため数えない。
    `remerge`は、取り込みを自動マージの結果と比べる（Git 2.35以降。このスクリプトは統合する場所だけで動く）。
    """
    argv = ["log", "--first-parent", "--diff-merges=remerge", "--format=", "--name-only", f"{head}..HEAD"]
    edited = git.output(argv, worktree).split("\n")
    return any(path and not pathlib.PurePosixPath(path).match(".claude/skills/*/SKILL.md") for path in edited)


def _ended(ticket: dict[str, Any], lane: Lane) -> str | None:
    """この順番待ちが終わっていれば理由を返す。自分の順番待ちでは担当の稼働を問わない。  pyfltr: allow-comment"""
    path = pathlib.Path(ticket["record"])
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "レーンの回収"
    if str(record.get("lane_started_at", "")) != ticket["started"]:
        return "レーンの回収"
    if lane_records.is_ancestor(lane.worktree, ticket["head"], lane.target):
        return "統合"
    if _blocked_after(path, ticket["joined_at"]):
        return "blocked"
    worktree = pathlib.Path(record["worktree"])
    if not worktree.is_dir():
        return "レーンの回収"
    if _fixed_after(worktree, ticket["head"]):
        return "候補の直し"
    if path == lane.record_path or any(process.exists() for process in recorded_processes(ticket)):
        return None
    return None if lane_workers.is_working(lane_workers.Lane(path, record)) else "担当の終了"


@contextlib.contextmanager
def _state(lane: Lane) -> Generator[dict[str, list[dict[str, Any]]]]:
    directory = verification_records.records_dir(lane.worktree)
    assert directory is not None
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / _FILE
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as stream:
        file_lock.acquire_lock(stream)
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            state = data.setdefault(lane.base_branch, {"queue": [], "history": []})
            yield state
            state["history"] = state["history"][-_MAX_HISTORY:]
            atomic_file.atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        finally:
            file_lock.release_lock(stream)


def _close(state: dict[str, list[dict[str, Any]]], ticket: dict[str, Any], reason: str) -> None:
    state["queue"].remove(ticket)
    kept = {key: ticket[key] for key in ("record", "head", "joined_at", "turn_at")}
    state["history"].append({**kept, "left_at": time.time(), "reason": reason})


def enter(lane: Lane, head: str) -> int:
    """列に並び、前にいるレーンの数を返す。0なら順番を持つ。候補を直すまで位置を保つ。  pyfltr: allow-comment"""
    with _state(lane) as state:
        queue = state["queue"]
        for ticket in list(queue):
            if reason := _ended(ticket, lane):
                _close(state, ticket, reason)
        mine: dict[str, Any] | None = next((ticket for ticket in queue if ticket["record"] == str(lane.record_path)), None)
        if mine is None:
            mine = {"record": str(lane.record_path), "started": lane.started, "joined_at": time.time(), "turn_at": None}
            queue.append(mine)
        me = ProcessIdentity.of(os.getpid())
        mine.update(head=head, processes=[me.payload()] if me is not None else [])
        ahead = queue.index(mine)
        if ahead == 0 and mine["turn_at"] is None:
            mine["turn_at"] = time.time()
        return ahead


def leave(lane: Lane, reason: str) -> None:
    """順番を次のレーンへ返す。並んでいなければ何もしない。  pyfltr: allow-comment"""
    with _state(lane) as state:
        for ticket in [ticket for ticket in state["queue"] if ticket["record"] == str(lane.record_path)]:
            _close(state, ticket, reason)
