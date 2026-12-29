import asyncio
import concurrent.futures
import datetime
import json
import os
import pathlib
import threading
import time
import typing

import pytest

from agent_toolkit._atk import session_scan
from agent_toolkit._atk.serve import agent_records, sessions, sessions_events, sessions_local
from agent_toolkit._testing.serve_sessions_support import (
    _age,
    _claude_record,
    _codex_record,
    _context,
    _count_record_opens,
    _load_remote_helper,
    _retained_characters,
    _runner_returning,
    _write,
)


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("remote", [False, True])
def test_listing_retains_messages_only_for_current_display(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str, remote: bool
) -> None:
    helper = _load_remote_helper()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(sessions_local, "MAX_LIST_ENTRIES", 1)
    monkeypatch.setattr(helper, "MAX_LIST_ENTRIES", 1)
    context = _context(tmp_path)
    index = context.state.record_index
    first_line = "表示" * 32768
    paths: list[pathlib.Path] = []

    def write_corpus(length: int) -> None:
        paths.clear()
        for number in range(64):
            identity = f"00000000-0000-4000-8000-{number:012d}"
            timestamp = f"2026-09-01T00:{number // 60:02d}:{number % 60:02d}Z"
            text = "祖先" if number == 0 else first_line + "\n続き" if number == 63 else "選外" + "x" * length
            if engine == "claude":
                path = tmp_path / "claude/projects/repo" / f"{identity}.jsonl"
                records: list[dict[str, typing.Any]] = [
                    {"type": "user", "cwd": "/work", "timestamp": timestamp, "message": {"content": text}}
                ]
                if number == 0:
                    records.extend(
                        [
                            {
                                "type": "assistant",
                                "message": {
                                    "content": [{"type": "tool_use", "id": "start", "name": "mcp__agents_server__start"}]
                                },
                            },
                            {
                                "type": "user",
                                "toolUseResult": {"session_id": "00000000-0000-4000-8000-000000000063"},
                                "message": {"content": [{"type": "tool_result", "tool_use_id": "start"}]},
                            },
                        ]
                    )
            else:
                path = tmp_path / "codex/sessions/2026/09/01" / f"rollout-{identity}.jsonl"
                payload: dict[str, typing.Any] = {"cwd": "/work", "timestamp": timestamp}
                if number == 63:
                    payload["source"] = {
                        "subagent": {"thread_spawn": {"parent_thread_id": "00000000-0000-4000-8000-000000000000"}}
                    }
                records = [
                    {"type": "session_meta", "payload": payload},
                    {"type": "response_item", "payload": {"role": "user", "content": [{"text": text}]}},
                ]
            paths.append(_write(path, records))
        _age(*paths)

    intermediate: list[int] = []
    original_limit = sessions.session_parents.limit_with_ancestors

    def observe_limit(entries: typing.Any, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        intermediate.append(_retained_characters(entries))
        assert "選外" not in repr(entries)
        return original_limit(entries, *args, **kwargs)

    monkeypatch.setattr(sessions.session_parents, "limit_with_ancestors", observe_limit)

    def listing() -> list[dict[str, typing.Any]]:
        if remote:
            return helper._list_payload(index=index)["entries"]
        return [entry.to_json() for entry in sessions.list_local_sessions(context)]

    retained: list[int] = []
    outputs: list[list[dict[str, typing.Any]]] = []
    for length in (65536, 262144):
        write_corpus(length)
        outputs.append(listing())
        retained.append(_retained_characters(index._records))
        assert "選外" not in repr(index._records)
        assert "選外" not in repr(index._messages)
    assert retained[0] == retained[1]
    assert intermediate[0] == intermediate[1]
    assert outputs[0] == outputs[1]
    assert [entry["first_user_message"] for entry in outputs[1]] == [first_line, "祖先"]
    assert outputs[1][0]["parent_path"] == str(paths[0])

    opened = _count_record_opens(monkeypatch)
    assert listing() == outputs[1]
    assert not opened
    monkeypatch.setattr(helper if remote else sessions_local, "MAX_LIST_ENTRIES", 0)
    assert not listing()
    assert not index._messages


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "2049通常記録と親・サブエージェント記録で一覧3回と追記を行い、2000件を超える実ファイルの再読抑止を検証する"
        "（Linux CI CPU合計最大0.794秒）。"
    ),
)
def test_listing_reuses_unchanged_records_beyond_two_thousand(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "claude" / "projects" / "proj"
    records = [
        _write(
            project / f"session-{index:05d}.jsonl",
            [
                {
                    "type": "user",
                    "timestamp": f"2026-08-01T00:{index // 60 % 60:02d}:{index % 60:02d}Z",
                    "message": {"content": f"会話{index}"},
                }
            ],
        )
        for index in range(2049)
    ]

    parent = _write(
        project / "parent.jsonl", [{"type": "user", "timestamp": "2026-09-02T00:00:00Z", "message": {"content": "親"}}]
    )
    records.append(parent)
    child = _codex_record(tmp_path)
    _age(*records, child)
    context = _context(tmp_path)
    opened = _count_record_opens(monkeypatch)

    reads = []
    launched = sessions_local.agents_db.launched

    def counted(root):
        reads.append(root)
        return launched(root)

    monkeypatch.setattr(sessions_local.agents_db, "launched", counted)
    first = sessions.list_local_sessions(context)
    first_open_count = len(opened)
    opened.clear()
    second = sessions.list_local_sessions(context)

    assert first_open_count >= 2050
    assert not opened
    assert second == first

    _write(
        parent,
        [
            {"type": "user", "timestamp": "2026-09-02T00:00:00Z", "message": {"content": "親"}},
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "id": "start", "name": "mcp__agents_server__start", "input": {}}]},
            },
            {
                "type": "user",
                "toolUseResult": {"session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
                "message": {"content": [{"type": "tool_result", "tool_use_id": "start", "content": "起動"}]},
            },
        ],
    )
    added = _write(
        project / "added.jsonl", [{"type": "user", "timestamp": "2026-09-03T00:00:00Z", "message": {"content": "追加"}}]
    )
    opened.clear()
    third = {entry.path: entry for entry in sessions.list_local_sessions(context)}

    assert len(reads) <= 3, "一覧ごとに担当の全件を重ねて読んだ"
    assert set(opened) == {parent, added}
    assert third[str(parent)].size == parent.stat().st_size
    assert third[str(parent)].updated_at == sessions._isoformat(parent.stat().st_mtime)
    assert third[str(child)].parent_path == str(parent)
    assert str(added) in third


def test_initial_list_scans_metadata_then_reads_displayed_messages(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude = _claude_record(tmp_path)
    child = _codex_record(tmp_path)
    parent = _write(
        tmp_path / "claude" / "projects" / "proj" / "parent.jsonl",
        [
            {"type": "user", "timestamp": "2026-09-02T00:00:00Z", "message": {"content": "親"}},
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "id": "start", "name": "mcp__agents_server__start", "input": {}}]},
            },
            {
                "type": "user",
                "toolUseResult": {"session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
                "message": {"content": [{"type": "tool_result", "tool_use_id": "start", "content": "起動"}]},
            },
        ],
    )
    context = _context(tmp_path)
    opened = _count_record_opens(monkeypatch)

    entries = {entry.path: entry for entry in sessions.list_local_sessions(context)}

    assert sorted(opened) == sorted([claude, child, parent] * 2)
    assert entries[str(child)].parent_path == str(parent)
    assert entries[str(claude)].first_user_message == "やあ"


@pytest.mark.asyncio
async def test_concurrent_list_requests_share_one_listing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _claude_record(tmp_path)
    runner, remote_calls = _runner_returning(
        {"host": "remote", "entries": [{"engine": "claude", "session_id": "r", "path": "/remote/r.jsonl"}]}
    )
    context = _context(tmp_path, remote_hosts=["remote"], ssh_runner=runner)
    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []
    original = sessions.list_local_sessions

    def slow_scan(scan_context: sessions.SessionsContext) -> list[sessions.SessionSummary]:
        calls.append(1)
        started.set()
        release.wait()
        return original(scan_context)

    monkeypatch.setattr(sessions, "list_local_sessions", slow_scan)

    first = asyncio.ensure_future(sessions.list_sessions(context))
    await asyncio.to_thread(started.wait)
    second = asyncio.ensure_future(sessions.list_sessions(context))
    await asyncio.sleep(0)
    release.set()
    (first_entries, _), (second_entries, _) = await asyncio.gather(first, second)

    assert calls == [1]
    assert len(remote_calls) == 1
    assert first_entries == second_entries
    assert {entry.host for entry in first_entries} == {"local-host", "remote"}

    await sessions.list_sessions(context)
    assert calls == [1, 1]
    assert len(remote_calls) == 2


def test_overlapping_local_lists_keep_appended_record(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = _context(tmp_path)
    record = _claude_record(tmp_path)
    tracker = sessions.session_watch.RecordChangeTracker(
        [(tmp_path / "claude" / "projects", "claude")], lambda _refresh, _records: None, debounce_sec=60.0
    )
    context.state.record_watch = sessions.session_watch.RecordWatch(tracker)
    consumed = threading.Event()
    competing = threading.Event()
    take = tracker.take_list_changes
    lock = context.state.local_list_lock

    class ObservedLock:
        def __enter__(self) -> None:
            if lock.locked():
                competing.set()
            lock.acquire()

        def __exit__(self, *_args: object) -> None:
            lock.release()

    def held() -> tuple[bool, frozenset[str]]:
        changes = take()
        if changes[1]:
            consumed.set()
            assert competing.wait()
        return changes

    try:
        sessions.list_local_sessions(context)
        with record.open("a", encoding="utf-8") as stream:
            stream.write("{}\n")
        os.utime(record, (1700000000, 1700000000))
        tracker.record_changed(record)
        monkeypatch.setattr(context.state, "local_list_lock", ObservedLock())
        monkeypatch.setattr(tracker, "take_list_changes", held)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(sessions.list_local_sessions, context)
            assert consumed.wait()
            second = pool.submit(sessions.list_local_sessions, context)
            second.add_done_callback(lambda _: competing.set())
            stat = record.stat()
            for entries in (first.result(), second.result(), sessions.list_local_sessions(context)):
                [entry] = entries
                assert entry.size == stat.st_size
                assert entry.updated_at == datetime.datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat()
    finally:
        tracker.stop()


def test_local_listing_reuses_previous_result_until_the_listed_set_may_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    record = _claude_record(tmp_path)
    tracker = sessions.session_watch.RecordChangeTracker(
        [(tmp_path / "claude" / "projects", "claude"), (tmp_path / "codex" / "sessions", "codex")],
        lambda _refresh, _records: None,
        debounce_sec=60.0,
    )
    context.state.record_watch = sessions.session_watch.RecordWatch(tracker)
    scans: list[int] = []
    original = sessions.session_record_format.claude_session_records

    def counting(claude_home: pathlib.Path) -> typing.Any:
        scans.append(1)
        return original(claude_home)

    monkeypatch.setattr(sessions.session_record_format, "claude_session_records", counting)
    try:
        first = sessions.list_local_sessions(context)
        assert [entry.path for entry in first] == [str(record)]
        assert len(scans) == 1

        with record.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "user", "message": {"content": "続き"}}, ensure_ascii=False) + "\n")
        tracker.record_changed(record)
        appended = sessions.list_local_sessions(context)
        assert len(scans) == 1
        assert appended[0].size == record.stat().st_size != first[0].size
        assert appended[0].first_user_message == first[0].first_user_message

        tracker.structure_changed()
        sessions.list_local_sessions(context)
        assert len(scans) == 2

        monkeypatch.setattr(sessions_local, "LOCAL_LIST_REUSE_SEC", 0.0)
        rescan_started = threading.Event()
        rescan_release = threading.Event()

        finish = context.state.record_index.finish_scan

        def held() -> None:
            rescan_started.set()
            assert rescan_release.wait()
            finish()

        monkeypatch.setattr(context.state.record_index, "finish_scan", held)
        expired = sessions.list_local_sessions(context)
        assert [entry.path for entry in expired] == [str(record)]
        assert rescan_started.wait()
        try:
            with record.open("a", encoding="utf-8") as stream:
                stream.write("{}\n")
            tracker.record_changed(record)
            assert sessions.list_local_sessions(context)[0].size == record.stat().st_size
        finally:
            rescan_release.set()
        for thread in threading.enumerate():
            if thread.name == "atk-serve-session-rescan":
                thread.join()
        assert len(scans) == 3
        assert not context.state.local_rescan_running
        monkeypatch.setattr(sessions_local, "LOCAL_LIST_REUSE_SEC", 3600.0)
        assert sessions.list_local_sessions(context)[0].size == record.stat().st_size
    finally:
        tracker.stop()


@pytest.mark.asyncio
async def test_listed_set_change_returns_previous_list_and_refreshes_after_background_scan(
    tmp_path: pathlib.Path,
) -> None:
    context = _context(tmp_path)
    record = _claude_record(tmp_path)
    tracker = sessions.session_watch.RecordChangeTracker(
        [(tmp_path / "claude" / "projects", "claude"), (tmp_path / "codex" / "sessions", "codex")],
        lambda _refresh, _records: None,
        debounce_sec=60.0,
    )
    context.state.record_watch = sessions.session_watch.RecordWatch(tracker)
    context.state.watch_loop = asyncio.get_running_loop()
    queue = await sessions.subscribe(context.state)
    try:
        first = await asyncio.to_thread(sessions.list_local_sessions, context)
        assert [entry.path for entry in first] == [str(record)]
        added = _claude_record(tmp_path, project="-home-aki-other")
        tracker.structure_changed()
        previous = await asyncio.to_thread(sessions.list_local_sessions, context)
        assert [entry.path for entry in previous] == [str(record)]
        assert json.loads(await queue.get()) == {"type": "refresh"}
        refreshed = await asyncio.to_thread(sessions.list_local_sessions, context)
        assert sorted(entry.path for entry in refreshed) == sorted([str(record), str(added)])

        tracker.record_changed(added)
        added.unlink()
        with context.state.local_scan_lock:
            remaining = await asyncio.to_thread(sessions.list_local_sessions, context)
        assert [entry.path for entry in remaining] == [str(record)]
    finally:
        await sessions.unsubscribe(context.state, queue)
        tracker.stop()


def _launching(session_id: str, *, started: str) -> list[dict[str, typing.Any]]:
    return [
        {"type": "user", "timestamp": started, "message": {"content": "親"}},
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": "start", "name": "mcp__agents_server__start", "input": {}}]},
        },
        {
            "type": "user",
            "toolUseResult": {"session_id": session_id},
            "message": {"content": [{"type": "tool_result", "tool_use_id": "start", "content": "起動"}]},
        },
    ]


def _sorted_paths(located: dict[str, list[dict[str, str]]]) -> dict[str, list[str]]:
    return {identity: sorted(record["path"] for record in records) for identity, records in located.items()}


class _GrowingListing:
    """通知のあった会話だけを読む一覧と、同じ記録を最初から列挙した一覧を並べる。 pyfltr: allow-comment(判断の理由)"""

    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, remote: bool) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
        self._helper = _load_remote_helper() if remote else None
        self._tmp_path = tmp_path
        self.context = _context(tmp_path)
        self.tracker = sessions.session_watch.RecordChangeTracker(
            [
                (tmp_path / "claude" / "projects", "claude"),
                (tmp_path / "codex" / "sessions", "codex"),
                (tmp_path / "codex" / "archived_sessions", "codex"),
            ],
            lambda _refresh, _records: None,
            debounce_sec=60.0,
        )
        self.context.state.record_watch = sessions.session_watch.RecordWatch(self.tracker)
        self.agents = agent_records.AgentRecordIndex()
        self.enumerations: list[int] = []
        original = sessions.session_record_format.claude_session_records

        def counting(claude_home: pathlib.Path) -> typing.Any:
            self.enumerations.append(1)
            return original(claude_home)

        monkeypatch.setattr(sessions.session_record_format, "claude_session_records", counting)

    def listed(self) -> list[dict[str, typing.Any]]:
        if self._helper is not None:
            return self._helper._list_payload(self.tracker, self.context.state.record_index)["entries"]
        return [entry.to_json() for entry in sessions_local._scan_local_sessions(self.context, self.tracker)]

    def enumerated(self) -> list[dict[str, typing.Any]]:
        if self._helper is not None:
            entries = self._helper._list_payload()["entries"]
        else:
            entries = [entry.to_json() for entry in sessions.list_local_sessions(_context(self._tmp_path))]
        self.enumerations.pop()
        return entries


@pytest.mark.parametrize("remote", [False, True], ids=["local", "remote"])
def test_growing_sessions_are_listed_without_enumerating_every_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, remote: bool
) -> None:
    listing = _GrowingListing(tmp_path, monkeypatch, remote=remote)
    tracker = listing.tracker
    project = tmp_path / "claude" / "projects" / "repo"
    codex = _codex_record(tmp_path)
    parent = _write(project / "parent.jsonl", _launching("child", started="2026-09-02T00:00:00Z")[:1])
    same_time = {"type": "user", "timestamp": "2026-09-01T00:00:00Z", "message": {"content": "同時刻"}}
    _write(project / "z.jsonl", [same_time])
    identities = {"parent", "z", "child", "agent-a1", "other", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}

    def check(*paths: str) -> dict[str, dict[str, typing.Any]]:
        entries = listing.listed()
        assert entries == listing.enumerated()
        homes = (tmp_path / "claude", tmp_path / "codex")
        located = listing.agents.locate(*homes, identities, tracker)
        assert _sorted_paths(located) == _sorted_paths(agent_records.locate_agent_records(*homes, identities))
        listing.enumerations.pop()
        found = {entry["path"]: entry for entry in entries}
        assert set(paths) <= set(found)
        return found

    try:
        check(str(codex), str(parent))

        child = _write(project / "child.jsonl", [same_time])
        tracker.record_changed(child)
        assert check(str(child))[str(child)].get("parent_path") is None

        _write(parent, _launching("child", started="2026-09-02T00:00:00Z"))
        tracker.record_changed(parent)
        assert check()[str(child)]["parent_path"] == str(parent)

        subagent = _write(child.with_suffix("") / "subagents" / "agent-a1.jsonl", [same_time])
        tracker.record_changed(subagent)
        assert str(subagent) not in check()
        meta = subagent.with_suffix(".meta.json")
        meta.write_text(json.dumps({"spawnDepth": 1}), encoding="utf-8")
        tracker.record_changed(meta)
        assert check()[str(subagent)]["parent_path"] == str(child)

        saved = child.read_bytes()
        child.unlink()
        tracker.record_removed(child)
        assert not {str(child), str(subagent)} & check().keys()
        child.write_bytes(saved)
        tracker.record_changed(child)
        check(str(child), str(subagent))

        archived = tmp_path / "codex" / "archived_sessions" / codex.name
        archived.parent.mkdir()
        codex.rename(archived)
        tracker.record_changed(archived)
        assert str(codex) not in check(str(archived))
        tracker.record_removed(codex)
        check(str(archived))
        nested = _write(project / "child" / "tool-results" / "other.jsonl", [same_time])
        tracker.record_changed(nested)
        assert str(nested) not in check()

        # 会話の一覧とエージェントの一覧で1回ずつ。 pyfltr: allow-comment(判断の理由)
        assert len(listing.enumerations) == 2
        tracker.structure_changed()
        check()
        assert len(listing.enumerations) == 4
    finally:
        tracker.stop()


def test_changes_during_or_before_an_interrupted_scan_are_not_lost(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = _GrowingListing(tmp_path, monkeypatch, remote=False)
    tracker, index = listing.tracker, listing.context.state.record_index
    record = _claude_record(tmp_path)
    late = tmp_path / "claude" / "projects" / "late" / "late.jsonl"
    original = index.summary
    interrupt = False

    def summary(path: pathlib.Path, engine: str) -> typing.Any:
        result = original(path, engine)
        if interrupt:
            raise OSError("読み取りの途中の失敗")
        if not late.exists():
            _write(late, [{"type": "user", "timestamp": "2026-09-03T00:00:00Z", "message": {"content": "途中"}}])
            tracker.record_changed(late)
        return result

    try:
        assert [entry["path"] for entry in listing.listed()] == [str(record)]
        monkeypatch.setattr(index, "summary", summary)
        tracker.record_changed(record)
        assert [entry["path"] for entry in listing.listed()] == [str(record)]
        assert [entry["path"] for entry in listing.listed()] == [str(late), str(record)]
        assert len(listing.enumerations) == 1

        added = _claude_record(tmp_path, project="added")
        tracker.record_changed(added)
        interrupt = True
        with pytest.raises(OSError, match="途中の失敗"):
            listing.listed()
        interrupt = False
        assert {entry["path"] for entry in listing.listed()} == {str(record), str(late), str(added)}
    finally:
        tracker.stop()


def test_first_list_after_restart_reuses_saved_display_messages(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions.session_watch.RecordSummaryIndex, "_SAVE_INTERVAL_SEC", 0.0)
    record = _claude_record(tmp_path)
    old_ns = time.time_ns() - 10_000_000_000
    os.utime(record, ns=(old_ns, old_ns))
    first = _context(tmp_path, state_dir=tmp_path / "state")
    assert [entry.first_user_message for entry in sessions.list_local_sessions(first)] == ["やあ"]
    read: list[pathlib.Path] = []
    original = session_scan.first_user_message

    def recording(path: pathlib.Path, *args: typing.Any, **kwargs: typing.Any) -> str | None:
        read.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(session_scan, "first_user_message", recording)
    restarted = _context(tmp_path, state_dir=tmp_path / "state")
    assert [entry.first_user_message for entry in sessions.list_local_sessions(restarted)] == ["やあ"]
    assert not read


@pytest.mark.asyncio
async def test_first_list_after_restart_returns_saved_list_and_refreshes_after_background_scan(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _claude_record(tmp_path)
    first = _context(tmp_path, state_dir=tmp_path / "state")
    assert [entry.path for entry in sessions.list_local_sessions(first)] == [str(record)]
    added = _claude_record(tmp_path, project="-home-aki-other")
    restarted = _context(tmp_path, state_dir=tmp_path / "state")
    tracker = sessions.session_watch.RecordChangeTracker(
        [(tmp_path / "claude" / "projects", "claude"), (tmp_path / "codex" / "sessions", "codex")],
        lambda _refresh, _records: None,
        debounce_sec=60.0,
    )
    restarted.state.record_watch = sessions.session_watch.RecordWatch(tracker)
    restarted.state.watch_loop = asyncio.get_running_loop()
    scanned = threading.Event()
    release = threading.Event()
    original = sessions_local._scan_local_sessions

    def gated(*args: typing.Any, **kwargs: typing.Any) -> list[sessions.SessionSummary]:
        scanned.set()
        assert release.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(sessions_local, "_scan_local_sessions", gated)
    queue = await sessions.subscribe(restarted.state)
    try:
        saved = await asyncio.to_thread(sessions.list_local_sessions, restarted)
        assert [entry.path for entry in saved] == [str(record)]
        await asyncio.to_thread(scanned.wait)
        release.set()
        assert json.loads(await queue.get()) == {"type": "refresh"}
        refreshed = await asyncio.to_thread(sessions.list_local_sessions, restarted)
        assert sorted(entry.path for entry in refreshed) == sorted([str(record), str(added)])
    finally:
        release.set()
        await sessions.unsubscribe(restarted.state, queue)
        tracker.stop()


class _RemoteLists:
    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sessions, "REMOTE_LIST_WAIT_SEC", 0.01)
        self.tmp_path = tmp_path
        self.answers: asyncio.Queue[str | Exception] = asyncio.Queue()
        self.reads = 0

    async def _run(self, _host: str, _op: str, _args: list[str]) -> str:
        self.reads += 1
        answer = await self.answers.get()
        if isinstance(answer, Exception):
            raise answer
        return answer

    def answer(self, name: str) -> None:
        entry = {"engine": "claude", "session_id": name, "path": f"/remote/{name}.jsonl"}
        self.answers.put_nowait(json.dumps({"entries": [entry]}))

    async def restarted(self) -> sessions.SessionsContext:
        self.answer("first")
        first = self.context()
        assert await self.listed(first) == ["first"]
        await asyncio.to_thread(_wait_for_file, self.tmp_path)
        return self.context()

    def context(self) -> sessions.SessionsContext:
        return _context(self.tmp_path, remote_hosts=["away"], ssh_runner=self._run)

    async def listed(self, context: sessions.SessionsContext) -> list[str]:
        entries, warnings = await sessions.list_sessions(context)
        assert not warnings
        return [entry.session_id for entry in entries if entry.host == "away"]


@pytest.mark.asyncio
async def test_append_while_waiting_for_remote_starts_fresh_listing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _RemoteLists(tmp_path, monkeypatch)
    context = remote.context()
    record = _claude_record(tmp_path)
    scanned = threading.Event()
    original = sessions.list_local_sessions

    def scan(source: sessions.SessionsContext) -> list[sessions.SessionSummary]:
        entries = original(source)
        scanned.set()
        return entries

    monkeypatch.setattr(sessions, "list_local_sessions", scan)
    loop = asyncio.get_running_loop()
    flushed: asyncio.Future[tuple[bool, list[tuple[str, str]]]] = loop.create_future()

    def notify(refresh: bool, records: list[tuple[str, str]]) -> None:
        loop.call_soon_threadsafe(flushed.set_result, (refresh, records))

    tracker = sessions.session_watch.RecordChangeTracker([(context.claude_home / "projects", "claude")], notify, debounce_sec=0)
    context.state.record_watch = sessions.session_watch.RecordWatch(tracker)
    first = asyncio.create_task(sessions.list_sessions(context))
    try:
        await asyncio.to_thread(scanned.wait)
        with record.open("a", encoding="utf-8") as stream:
            stream.write("{}\n")
        os.utime(record, (1700000000, 1700000000))
        tracker.record_changed(record)
        refresh, [(engine, path)] = await flushed
        assert not refresh
        await sessions_events.deliver_record(context.state, context.hostname, engine, path)
        second = asyncio.create_task(sessions.list_sessions(context))
        remote.answer("first")
        remote.answer("second")
        (previous, _), (current, _) = await asyncio.gather(first, second)
        stat = record.stat()
        [entry] = [item for item in current if item.path == str(record)]
        assert entry.size == stat.st_size
        assert entry.updated_at == datetime.datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat()
        assert entry not in previous
    finally:
        tracker.stop()


@pytest.mark.asyncio
async def test_slow_remote_list_returns_previous_entries_and_refreshes_when_it_arrives(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _RemoteLists(tmp_path, monkeypatch)
    context = await remote.restarted()
    queue = await sessions.subscribe(context.state)
    assert await remote.listed(context) == ["first"]
    assert await remote.listed(context) == ["first"]
    assert remote.reads == 2
    remote.answer("second")
    assert "refresh" in await queue.get()
    assert await remote.listed(context) == ["second"]
    assert remote.reads == 2


@pytest.mark.asyncio
async def test_change_during_a_slow_remote_list_is_read_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = _RemoteLists(tmp_path, monkeypatch)
    context = await remote.restarted()
    queue = await sessions.subscribe(context.state)
    assert await remote.listed(context) == ["first"]
    sessions_events.mark_remote_changed(context.state, "away")
    await sessions.deliver_refresh(context.state)
    assert "refresh" in await queue.get()
    assert await remote.listed(context) == ["first"]
    remote.answer("before")
    assert "refresh" in await queue.get()
    monkeypatch.setattr(sessions, "REMOTE_LIST_WAIT_SEC", None)
    remote.answer("after")
    assert await remote.listed(context) == ["after"]


@pytest.mark.asyncio
@pytest.mark.parametrize("during_read", [False, True])
async def test_append_on_a_remote_host_is_listed_without_reusing_the_late_list(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, during_read: bool
) -> None:
    remote = _RemoteLists(tmp_path, monkeypatch)
    context = await remote.restarted()
    queue = await sessions.subscribe(context.state)
    append = {"type": "record", "engine": "claude", "path": "/remote/first.jsonl"}
    assert await remote.listed(context) == ["first"]
    if during_read:
        await sessions_events._relay_remote_notification(context.state, "away", append)
        assert "record" in await queue.get()
    remote.answer("before")
    assert "refresh" in await queue.get()
    if not during_read:
        await sessions_events._relay_remote_notification(context.state, "away", append)
    monkeypatch.setattr(sessions, "REMOTE_LIST_WAIT_SEC", None)
    remote.answer("after")
    assert await remote.listed(context) == ["after"]


@pytest.mark.asyncio
async def test_unreachable_remote_host_keeps_its_warning_while_it_is_tried_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _RemoteLists(tmp_path, monkeypatch)
    context = await remote.restarted()
    queue = await sessions.subscribe(context.state)
    assert await remote.listed(context) == ["first"]
    remote.answers.put_nowait(ConnectionError("応答なし"))
    assert "refresh" in await queue.get()
    _, warnings = await sessions.list_sessions(context)
    assert remote.reads == 3
    assert [warning["host"] for warning in warnings] == ["away"]


@pytest.mark.asyncio
async def test_stopping_ends_the_reads_no_one_waits_for(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = _RemoteLists(tmp_path, monkeypatch)
    context = await remote.restarted()
    assert await remote.listed(context) == ["first"]
    read = context.state.remote_lists["away"].read
    assert read is not None and not read.done()
    await sessions.stop_remote_clients(context)
    assert read.cancelled()


def _wait_for_file(tmp_path: pathlib.Path) -> None:
    for thread in threading.enumerate():
        if thread.name == "atk-serve-remote-list":
            thread.join()
    assert list(tmp_path.rglob("remote-session-lists/*.json"))


@pytest.mark.asyncio
async def test_failed_remote_list_keeps_previous_entries_until_success(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _RemoteLists(tmp_path, monkeypatch)
    context = await remote.restarted()
    remote.answers.put_nowait(OSError("offline"))
    entries, warnings = await sessions.list_sessions(context)
    assert [entry.session_id for entry in entries] == ["first"]
    assert [warning["host"] for warning in warnings] == ["away"]
    remote.answers.put_nowait('{"entries":[]}')
    assert await remote.listed(context) == []
