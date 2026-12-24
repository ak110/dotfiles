"""レーンの担当が動いているかの判定と、対象ごとのレーン数。

レーン数を出すコマンド（`atk status`・`atk wi process-loop status`・`snapshot`）は`usage`の結果だけを出す。
pyfltr: allow-comment
"""

from __future__ import annotations

import collections
import dataclasses
import pathlib
import re
import time
from typing import Any

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import snapshot
from agent_toolkit._atk.wi import deferred_merge, frontmatter, lease_owner, listing_candidates
from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING
from agent_toolkit._common import private_notes, session_registry
lazy from agent_toolkit._atk.wi.listing_candidates import RepositorySnapshot

RUNNING = "担当が動作中"
STOPPED = "担当停止"
RECOVERY = "回収待ち"
UNKNOWN = "照合できない"
STATES = (RUNNING, STOPPED, RECOVERY)


def state(row: dict[str, Any]) -> str:
    """`resources`の1行（`lane_cleanup.summarize_resources`の要約）から、レーンの担当の状態を返す。  pyfltr: allow-comment"""
    if row.get("delete_action") == "removable":
        return RECOVERY
    if "worker_running" not in row:
        return UNKNOWN
    sessions = [session_registry.resolve_conversation(key) for key in row.get("delegate_sessions", [])]
    if row["worker_running"] or any(item.phase in session_registry.ACTIVE_PHASES for item in sessions):
        return RUNNING
    if any(item.phase is session_registry.Phase.UNREADABLE for item in sessions):
        return UNKNOWN
    return STOPPED


def classify(rows: list[dict[str, Any]], ready: set[str]) -> tuple[list[str], list[str]]:
    running, idle = [], []
    for row in rows:
        if row.get("recovered") or "worker_running" not in row:
            continue
        name = row.get("display_lane") or row["lane"]
        found = state(row)
        if found == RUNNING:
            running.append(name)
        elif found == STOPPED and (remaining := sorted(ready.intersection(row["remaining_wis"]))):
            idle.append(f"{name}（{row['lane']}）は担当停止。再開を判断する: {', '.join(remaining)}")
    return running, idle


@dataclasses.dataclass(frozen=True)
class Usage:
    """対象のレーンの使用と上限。使用中は`atk lane create`が空き番号を探す時に使用中とする割当を数える。

    pyfltr: allow-comment
    """

    states: tuple[str, ...]
    limit: int

    @property
    def full(self) -> bool:
        return len(self.states) >= self.limit

    def counts(self) -> dict[str, int]:
        found = collections.Counter(self.states)
        return {name: found[name] for name in (*STATES, UNKNOWN) if name != UNKNOWN or found[name]}

    def text(self) -> str:
        detail = "・".join(f"{name}{count}" for name, count in self.counts().items())
        return f"使用中{len(self.states)}/上限{self.limit}（{detail}）"

    def as_json(self) -> dict[str, Any]:
        return {"used": len(self.states), "limit": self.limit, "states": self.counts(), "text": self.text()}


def usage(scope: RepositorySnapshot, rows: list[dict[str, Any]]) -> Usage:
    """`rows`は`resources`の結果を対象をまたいで使い回す。統合を終えて回収していない割当は回収待ちとする。

    pyfltr: allow-comment
    """
    # lane_createはWIのCLIを通じてこのモジュールの呼び出し元へ戻るため、使う時に読み込む。  pyfltr: allow-comment
    from agent_toolkit._atk import lane_create, lane_records  # noqa: PLC0415

    by_path = {str(row.get("record_path")): row for row in rows}
    return Usage(
        tuple(
            RECOVERY if lane_records.allocation(dict(record))["integrated"] else state(by_path.get(str(path), {}))
            for path, record in lane_create.slot_records(scope.repository)
        ),
        scope.lane_limit,
    )


def collect(notes: pathlib.Path | None = None) -> tuple[list[str], list[str]]:
    notes = notes or private_notes.default_private_notes()
    rows, unknown = resources()
    if not rows:
        return classify(rows, set()) if not unknown else ([], unreadable(rows))
    entries = snapshot.scan_entries(notes)
    ready: set[str] = set()
    queue = snapshot.scan_queue(notes, time.time(), entries, actionable=ready)
    return from_queue(entries, ready, unknown=unknown or queue is None, rows=rows)


def resources() -> tuple[list[dict[str, Any]], bool]:
    """形の壊れた登録があっても、件数を出すコマンドを止めず、照合できない分として返す。  pyfltr: allow-comment"""
    from agent_toolkit._atk import lane_cleanup  # noqa: PLC0415

    try:
        return lane_cleanup.summarize_resources(frozenset())
    except OSError, ValueError, TypeError, KeyError, AttributeError:
        return [], True


def from_queue(
    entries: list[Any] | None, ready: set[str], *, unknown: bool = False, rows: list[dict[str, Any]] | None = None
) -> tuple[list[str], list[str]]:
    if rows is None:
        rows, incomplete = resources()
        unknown |= incomplete
    ready = ready.difference(
        entry.path.name
        for entry in entries or []
        if frontmatter.is_observation(entry.metadata) or deferred_merge.observation_only(entry.text)
    )
    running, idle = classify(rows, ready)
    if unknown:
        idle += unreadable(rows)
    return running, idle


def unreadable(rows: list[dict[str, Any]]) -> list[str]:
    """照合できない分ごとの、読めない登録・理由・次の操作。  pyfltr: allow-comment"""
    return [
        f"レーン{row.get('display_lane') or row['lane']}を照合できない: {row['reason']}"
        f"（登録: {row['record_path']}）。{row['next_action']}"
        for row in rows
        if row.get("delete_action") == "indeterminate"
    ] or ["レーンの登録かWIキューを読めない。`atk lane list`と`atk wi list`で読めないファイルを確かめる"]


def _has_worker(entry: Any, rows: list[dict[str, Any]], *, in_lane: bool) -> bool:
    """この場所のprocess-loopが動かす項目に担当がいるか。別の場所とユーザーの会話の項目は、担当がいるものとする。

    pyfltr: allow-comment
    """
    if entry.state != WI_STATE_PROCESSING:
        return False
    holder = lease_owner.holder_of(entry.metadata)
    if holder is not None:
        if not holder.place.same(place.current()):
            return True
        if isinstance(holder, lease_owner.Owner) and holder.kind in {lease_owner.Kind.CONVERSATION, lease_owner.Kind.USER}:
            return True
        if (
            isinstance(holder, lease_owner.Owner)
            and holder.kind is lease_owner.Kind.DELEGATE
            and holder.session is not None
            and session_registry.resolve_conversation(holder.session).phase in session_registry.ACTIVE_PHASES
        ):
            return True
    return in_lane_worker(entry.path.name, rows, in_lane=in_lane)


def in_lane_worker(name: str, rows: list[dict[str, Any]], *, in_lane: bool) -> bool:
    """割り当てたレーンの担当が動いているか。確かめられないレーンは動いているものとする。  pyfltr: allow-comment"""
    lanes = [row for row in rows if name in row.get("remaining_wis", [])]
    # レーンの残りにない割り当て済みのWIは、処置を終えて公開を待っている。  # pyfltr: allow-comment
    return in_lane if not lanes else any(state(row) != STOPPED for row in lanes)


def unattended(entries: list[Any], divisions: dict[str, str], rows: list[dict[str, Any]]) -> list[str]:
    """`divisions`（名前と区分）のWIのうち、担当が動いていないもの。  pyfltr: allow-comment"""
    return sorted(
        entry.path.name
        for entry in entries
        if (division := divisions.get(entry.path.name)) is not None
        and not _has_worker(entry, rows, in_lane=division == listing_candidates.IN_LANE)
    )


def report(text: str, running: list[str], idle: list[str]) -> str:
    heading = re.search(r"(?m)^##[ \t]+進行中の変更[ \t]*$", text)
    if not heading or not (running or idle):
        return text
    checked = "稼働を確認したレーン: " + ("、".join(running) or "なし")
    return "\n".join([text[: heading.end()], checked, *idle, text[heading.end() :]])
