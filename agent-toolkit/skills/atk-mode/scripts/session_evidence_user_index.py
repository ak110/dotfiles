from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import itertools
import os
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from agent_toolkit._common import (
    background_priority,
    derived_index,
    file_lock,
    host_homes,
    launch_tree,
    session_record_paths,
    state_paths,
)
from session_evidence_extract import (
    _CollectedRecord,
    _is_subagent_record,
    _load_records_checked,
    _unresolved_events,
    _UnresolvedRecord,
)
from session_evidence_user_events import _query_user_events, user_event_in_period

_UNRELATED = frozenset(
    {
        "agent_toolkit._agents_server.tool_names",
        "agent_toolkit._atk.session_record_format",
        "agent_toolkit._common.agents_db",
        "agent_toolkit._common.agents_server_tools",
        "agent_toolkit._common.background_priority",
        "agent_toolkit._common.bash_invocations",
        "agent_toolkit._common.codex_execution_inputs",
        "agent_toolkit._common.derived_index",
        "agent_toolkit._common.display_time",
        "agent_toolkit._common.file_lock",
        "agent_toolkit._common.file_times",
        "agent_toolkit._common.host_homes",
        "agent_toolkit._common.json_file",
        "agent_toolkit._common.launch_tree",
        "agent_toolkit._common.next_action",
        "agent_toolkit._common.session_layout",
        "agent_toolkit._common.shell_segments",
        "agent_toolkit._common.shell_tokens",
        "agent_toolkit._common.state_paths",
        "agent_toolkit._common.storage_locations",
        "session_conversation_arrivals",
        "session_evidence_extract_commands",
        "session_evidence_extract_runtimes",
        "session_evidence_records",
        "session_evidence_tool_calls",
        "session_evidence_tool_calls_records",
    }
)
"""発話の取り出しが読み込むだけで、索引に残す発話を変えないモジュール。

これらの先にはパッケージのほぼ全体があり、含めると、発話と関係のない更新のたびに数十GBの記録を読み直す。
ここから名前を借りて発話を選ぶ処理を足す時は、その定義元を直接読み込む。 pyfltr: allow-comment(判断の理由)
"""


_UNUSED_SECONDS = 7 * 24 * 60 * 60

type _Read = tuple[str, list[dict[str, Any]] | _UnresolvedRecord]


def _read(key: str, projects: Path, codex_home: Path) -> _Read:
    path = Path(key)
    loaded = _load_records_checked(key)
    if loaded.records is None and not path.is_relative_to(projects) and not path.exists():
        moved = session_record_paths.moved_codex_record(path, codex_home)
        if moved is not None and moved != path:
            key, path = str(moved), moved
            loaded = _load_records_checked(key)
    if loaded.records is None:
        failure = loaded.failure
        return key, _UnresolvedRecord(
            key, 0, reason=failure.reason if failure else "読取失敗", failure_line=failure.line if failure else None
        )
    claude = path.is_relative_to(projects)
    item = _CollectedRecord(key, path, loaded.records, "claude" if claude else "codex", None, None, None, "main")
    users = _query_user_events(item, None, None, None)
    if users and claude:
        automated = {
            row.line
            for row in loaded.records
            if row.entry.get("entrypoint") == "sdk-cli"
            or row.entry.get("promptSource") == "sdk"
            or row.entry.get("turnOrigin") == "sdk"
        }
        users = [event for event in users if event["line"] not in automated or "user_response" in event]
    if users and (
        session_record_paths.is_subagent_record(path)
        or _is_subagent_record([row.entry for row in loaded.records])
        or any(
            row.entry.get("type") == "session_meta"
            and isinstance(payload := row.entry.get("payload"), dict)
            and (
                payload.get("originator") in ("codex_exec", "codex-exec")
                or payload.get("source") == "exec"
                or isinstance(source := payload.get("source"), dict)
                and "subagent" in source
            )
            for row in loaded.records
        )
    ):
        users = [event for event in users if "user_response" in event]
    events = [
        *users,
        *_unresolved_events([_UnresolvedRecord(key, 0, reason=gap.reason, failure_line=gap.line) for gap in loaded.gaps]),
    ]
    return key, events


def _read_many(keys: list[str], projects: Path, codex_home: Path) -> Iterator[_Read]:
    workers = min(4, os.process_cpu_count() or 1)
    if workers < 2 or len(keys) < 32:
        for key in keys:
            yield _read(key, projects, codex_home)
        return
    with concurrent.futures.ProcessPoolExecutor(max_workers=workers, initializer=background_priority.start_pool_worker) as pool:
        yield from pool.map(_read, keys, itertools.repeat(projects), itertools.repeat(codex_home), buffersize=workers * 2)


def scan_users(
    pattern: re.Pattern[str], since: datetime.datetime | None = None, boundary: datetime.datetime | None = None
) -> list[dict[str, Any]]:
    roots = (
        host_homes.claude_config_dir() / "projects",
        *session_record_paths.codex_record_roots(host_homes.codex_home().absolute()),
    )
    directory = state_paths.state_dir() / "session-review" / "user-events"
    code = derived_index.code_version(__name__, script_root=Path(__file__).parent, executable_only=True, unrelated=_UNRELATED)
    index = directory / f"{code}.json"
    with contextlib.ExitStack() as stack:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            lock = stack.enter_context(index.with_suffix(".lock").open("a+b"))
            file_lock.acquire_until(lock, time.monotonic() + 1800, target=str(index))
        except OSError:
            # 状態の保存先が使えない時も元の記録は照会できる。 pyfltr: allow-comment(判断の理由)
            pass
        else:
            stack.callback(file_lock.release_lock, lock)
        values, missing = _refresh(roots, index, code)
    with contextlib.suppress(OSError):
        os.utime(index)
    _remove_unused(directory)
    tree = launch_tree.current()
    matches = []
    diagnostics = _unresolved_events(list(dict.fromkeys(missing)))
    for events in values.values():
        for event in events:
            if event["kind"] != "user":
                diagnostics.append(event)
            elif pattern.search(event["text"]) and (
                tree is None or "user_response" in event or tree.parent(event["session_id"]) is None
            ):
                selected = user_event_in_period(event, since, boundary)
                if selected is not None:
                    if selected["kind"] == "user":
                        matches.append(selected)
                    else:
                        diagnostics.append(selected)
    matches.sort(key=lambda event: (event.get("timestamp") or "", event["record"], event["line"]))
    summary = {
        "kind": "summary",
        "count": len(matches),
        "scan_roots": [str(root) for root in roots],
        "record_count": len(values),
        "unresolved_record_count": len({event["record"] for event in diagnostics if event["kind"] == "unresolved-record"}),
    }
    return [*matches, *diagnostics, summary]


def _remove_unused(directory: Path) -> None:
    """過去の発話の複製を増やし続けないよう、使われなくなった抽出処理の索引を消す。
    `user-events.json`は、抽出処理ごとに分ける前の配布物が使う索引。 pyfltr: allow-comment(判断の理由)
    """
    cutoff = time.time() - _UNUSED_SECONDS
    for index in (*directory.glob("*.json"), directory.with_suffix(".json")):
        with contextlib.suppress(OSError):
            if index.stat().st_mtime < cutoff:
                index.unlink()
                index.with_suffix(".lock").unlink(missing_ok=True)


def _refresh(
    roots: tuple[Path, Path, Path], index: Path, code: str
) -> tuple[dict[str, list[dict[str, Any]]], list[_UnresolvedRecord]]:
    missing: list[_UnresolvedRecord] = []
    listed = {}

    def unreadable(error: OSError) -> None:
        missing.append(_UnresolvedRecord(str(error.filename), 0, reason=str(error)))

    def readable_stat(path: Path) -> os.stat_result:
        if not os.access(path, os.R_OK):
            path.stat()
            raise PermissionError("読取権限がない")
        return path.stat()

    # 両方向の移動を検出するため、作業中の記録を列挙する前後に保管先を調べる。 pyfltr: allow-comment(判断の理由)
    projects, sessions, archive = roots
    codex_home = sessions.parent
    for root in (projects, archive, sessions, archive):
        for directory, _, names in root.walk(on_error=unreadable):
            for name in names:
                if not name.endswith(".jsonl") or (root != projects and not name.startswith("rollout-")):
                    continue
                path = directory / name
                try:
                    if root == projects:
                        stat = readable_stat(path)
                    else:
                        path, stat = session_record_paths.read_codex_record(path, codex_home, readable_stat)
                except OSError as error:
                    missing.append(_UnresolvedRecord(str(path), 0, reason=str(error)))
                    continue
                listed[str(path) if root == projects else name] = (str(path), path, derived_index.identity(stat))

    relocated: dict[str, list[dict[str, Any]]] = {}

    reading: Iterator[_Read] = iter(())

    def prepare(keys: list[str]) -> None:
        nonlocal reading
        reading = _read_many(keys, projects, codex_home)

    def derive(listed_key: str, _path: Path) -> list[dict[str, Any]] | None:
        key, events = next(reading)
        if isinstance(events, _UnresolvedRecord):
            missing.append(events)
            return None
        if listed_key != key:
            # 保管を解除して元の場所へ戻した時に、移動先の名前を索引から返さない。 pyfltr: allow-comment(判断の理由)
            relocated[key] = events
            return None
        return events

    values = derived_index.refreshed(index, code, listed.values(), derive, list, _decode, prepare=prepare)
    values.update(relocated)
    return values, missing


def _decode(events: list[Any]) -> list[dict[str, Any]]:
    for event in events:
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("record"), str)
            or (
                event.get("kind") != "unresolved-record"
                and (
                    event.get("kind") != "user"
                    or not isinstance(event.get("text"), str)
                    or not isinstance(event.get("line"), int)
                    or not isinstance(event.get("session_id"), str)
                )
            )
        ):
            raise ValueError("発話の索引が不正")
    return events
