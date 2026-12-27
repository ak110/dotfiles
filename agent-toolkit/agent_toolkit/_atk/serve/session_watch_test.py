import json
import math
import os
import pathlib
import threading
import time
import types
import typing

import pytest
import watchdog.events
from watchdog.events import DirCreatedEvent
from watchdog.observers import api, polling

from agent_toolkit._atk import session_scan
from agent_toolkit._atk.serve import session_watch


def _write(path: pathlib.Path, records: typing.Iterable[typing.Any], *, append: bool = False) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if append else "w", encoding="utf-8") as stream:
        stream.writelines(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    return path


class _Collector:
    def __init__(self) -> None:
        self.flushes: list[tuple[bool, list[tuple[str, str]]]] = []
        self.event = threading.Event()

    def __call__(self, refresh: bool, records: list[tuple[str, str]]) -> None:
        self.flushes.append((refresh, sorted(records)))
        self.event.set()

    def wait(self, predicate: typing.Callable[[], bool], seconds: float | None = None) -> bool:
        deadline = None if seconds is None else time.monotonic() + seconds
        while not predicate():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            self.event.wait(remaining)
            self.event.clear()
        return True

    @property
    def refreshed(self) -> bool:
        return any(refresh for refresh, _ in self.flushes)

    @property
    def records(self) -> set[tuple[str, str]]:
        return {record for _, records in self.flushes for record in records}


def _tracker(tmp_path: pathlib.Path, collector: _Collector) -> session_watch.RecordChangeTracker:
    return session_watch.RecordChangeTracker(
        [(tmp_path / "claude" / "projects", "claude"), (tmp_path / "codex" / "sessions", "codex")],
        collector,
        debounce_sec=0.01,
    )


def test_append_to_listed_record_notifies_only_the_record(tmp_path: pathlib.Path) -> None:
    collector = _Collector()
    tracker = _tracker(tmp_path, collector)
    path = _write(tmp_path / "claude" / "projects" / "p" / "s.jsonl", [{"type": "user", "message": {"content": "a"}}])
    tracker.begin_listing()(str(path), True)

    tracker.record_changed(path)
    tracker.record_changed(path)

    assert collector.wait(lambda: bool(collector.flushes))
    assert collector.flushes == [(False, [("claude", str(path))])]


def test_first_user_message_in_excluded_record_requests_list_refresh(tmp_path: pathlib.Path) -> None:
    collector = _Collector()
    tracker = _tracker(tmp_path, collector)
    path = _write(tmp_path / "codex" / "sessions" / "2026" / "09" / "26" / "rollout-x.jsonl", [{"type": "session_meta"}])
    tracker.begin_listing()(str(path), False)

    tracker.record_changed(path)
    assert collector.wait(lambda: bool(collector.flushes))
    assert not collector.refreshed

    _write(path, [{"type": "response_item", "payload": {"role": "user", "content": []}}], append=True)
    tracker.record_changed(path)

    assert collector.wait(lambda: collector.refreshed)


def test_created_record_without_user_message_does_not_request_list_refresh(tmp_path: pathlib.Path) -> None:
    collector = _Collector()
    tracker = _tracker(tmp_path, collector)
    empty = _write(tmp_path / "claude" / "projects" / "p" / "e.jsonl", [{"type": "mode"}])
    spoken = _write(tmp_path / "claude" / "projects" / "p" / "u.jsonl", [{"type": "user", "message": {"content": "a"}}])

    tracker.record_changed(empty)
    assert collector.wait(lambda: bool(collector.flushes))
    assert not collector.refreshed
    tracker.record_changed(spoken)

    assert collector.wait(lambda: collector.refreshed)


def test_removal_requests_refresh_only_for_records_that_may_be_listed(tmp_path: pathlib.Path) -> None:
    collector = _Collector()
    tracker = _tracker(tmp_path, collector)
    excluded = tmp_path / "claude" / "projects" / "p" / "e.jsonl"
    listed = tmp_path / "claude" / "projects" / "p" / "l.jsonl"
    prime = tracker.begin_listing()
    prime(str(excluded), False)
    prime(str(listed), True)

    tracker.record_removed(excluded)

    tracker.flush()
    assert not collector.flushes
    tracker.record_removed(listed)

    assert collector.wait(lambda: collector.refreshed)


def test_paths_outside_the_record_roots_are_ignored(tmp_path: pathlib.Path) -> None:
    collector = _Collector()
    tracker = _tracker(tmp_path, collector)
    outside = _write(tmp_path / "other" / "s.jsonl", [{"type": "user"}])
    not_rollout = _write(tmp_path / "codex" / "sessions" / "2026" / "note.jsonl", [{"payload": {"role": "user"}}])

    tracker.record_changed(outside)
    tracker.record_changed(not_rollout)
    tracker.flush()

    assert not collector.flushes


def test_record_watch_detects_records_under_roots_created_after_start(tmp_path: pathlib.Path) -> None:
    collector = _Collector()
    tracker = _tracker(tmp_path, collector)
    (tmp_path / "claude").mkdir()
    watch = session_watch.RecordWatch(tracker)
    watch.start()
    try:
        (tmp_path / "claude" / "projects").mkdir()
        assert collector.wait(lambda: collector.refreshed)
        collector.flushes.clear()

        path = _write(
            tmp_path / "claude" / "projects" / "new-project" / "s.jsonl", [{"type": "user", "message": {"content": "a"}}]
        )
        assert collector.wait(lambda: collector.refreshed)
        collector.flushes.clear()
        tracker.begin_listing()(str(path), True)

        _write(path, [{"type": "assistant", "message": {"content": "b"}}], append=True)

        assert collector.wait(lambda: ("claude", str(path)) in collector.records)
        assert not collector.refreshed
    finally:
        watch.stop()


def test_record_watch_reports_a_directory_moved_out_of_the_roots(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tracker = _tracker(tmp_path, _Collector())
    project = tmp_path / "claude" / "projects" / "p"
    _write(project / "s.jsonl", [{"type": "user", "message": {"content": "a"}}])
    removed = threading.Event()
    original = tracker.directory_removed

    def directory_removed() -> None:
        original()
        removed.set()

    monkeypatch.setattr(tracker, "directory_removed", directory_removed)
    watch = session_watch.RecordWatch(tracker)
    watch.start()

    def read(path: pathlib.Path) -> types.SimpleNamespace:
        return types.SimpleNamespace(path=str(path))

    groups = session_watch.RecordGroups(lambda path: [read(path)], read)

    def listed() -> list[str]:
        groups.refresh(tmp_path / "claude", tmp_path / "codex", tracker, full_every=math.inf)
        return [record.path for record in groups.records()]

    try:
        assert listed() == [str(project / "s.jsonl")]
        project.rename(tmp_path / "moved")
        assert removed.wait(30)
        assert not listed()
    finally:
        watch.stop()


def test_record_watch_refreshes_list_when_events_are_lost(tmp_path: pathlib.Path) -> None:
    collector = _Collector()
    tracker = _tracker(tmp_path, collector)
    root = tmp_path / "claude" / "projects"
    root.mkdir(parents=True)
    watch = session_watch.RecordWatch(tracker)
    watch.start()
    try:
        tracker.take_list_changes()
        assert watch._watches is not None  # noqa: SLF001
        watch._watches.handle(watchdog.events.EventsLostEvent(str(root), is_directory=True))
        assert tracker.take_list_changes()[0]
        assert collector.wait(lambda: collector.refreshed)
    finally:
        watch.stop()


def test_record_watch_stops_refreshing_on_unrelated_directories_after_root_creation(tmp_path: pathlib.Path) -> None:
    collector = _Collector()
    tracker = _tracker(tmp_path, collector)
    (tmp_path / "claude").mkdir()
    watch = session_watch.RecordWatch(tracker)
    watch.start()
    try:
        (tmp_path / "claude" / "projects").mkdir()
        assert collector.wait(lambda: collector.refreshed)

        tracker.flush()
        collector.flushes.clear()

        (tmp_path / "claude" / "unrelated").mkdir()

        assert not collector.wait(lambda: collector.refreshed, seconds=0.5)
    finally:
        watch.stop()


def test_record_watch_keeps_shared_ancestor_while_another_root_is_missing(tmp_path: pathlib.Path) -> None:
    collector = _Collector()
    tracker = _tracker(tmp_path, collector)
    watch = session_watch.RecordWatch(tracker)
    watch.start()
    try:
        (tmp_path / "claude").mkdir()
        (tmp_path / "claude" / "projects").mkdir()
        assert collector.wait(lambda: collector.refreshed)
        tracker.flush()
        collector.flushes.clear()

        (tmp_path / "codex").mkdir()
        (tmp_path / "codex" / "sessions").mkdir()
        assert collector.wait(lambda: collector.refreshed)
        collector.flushes.clear()

        path = _write(
            tmp_path / "codex" / "sessions" / "2026" / "rollout-x.jsonl",
            [{"type": "response_item", "payload": {"role": "user", "content": []}}],
        )
        assert collector.wait(lambda: collector.refreshed)
        collector.flushes.clear()
        tracker.begin_listing()(str(path), True)

        _write(path, [{"type": "response_item", "payload": {"role": "assistant", "content": []}}], append=True)

        assert collector.wait(lambda: ("codex", str(path)) in collector.records)
    finally:
        watch.stop()


def test_record_watch_retries_a_failed_registration_on_the_next_check(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sessions"
    collector = _Collector()
    tracker = session_watch.RecordChangeTracker([(root, "codex")], collector, debounce_sec=0.01)
    observer = api.BaseObserver(polling.PollingEmitter, timeout=30)
    monkeypatch.setattr("watchdog.observers.Observer", lambda: observer)
    watch = session_watch.RecordWatch(tracker)
    watch.start()
    try:
        watches = watch._watches  # noqa: SLF001
        assert watches is not None
        root.mkdir()

        def unavailable(*_args: typing.Any, **_kwargs: typing.Any) -> None:
            raise PermissionError(str(root))

        with monkeypatch.context() as patch:
            patch.setattr(observer, "schedule", unavailable)
            watches.handle(DirCreatedEvent(str(root)))
            assert not watches.watched() and root in watches.failures()
        tracker.take_list_changes()
        watches.handle(watchdog.events.EventsLostEvent(str(tmp_path), is_directory=True))
        assert watches.watched() == [root] and not watches.failures()
        assert tracker.take_list_changes()[0]
        assert collector.wait(lambda: collector.refreshed)
    finally:
        watch.stop()


@pytest.mark.parametrize("stop_first", [False, True])
def test_record_watch_orders_delivery_and_stop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop_first: bool
) -> None:
    root = tmp_path / "projects"
    root.mkdir()
    tracker = session_watch.RecordChangeTracker([(root, "claude")], _Collector())
    observer = api.BaseObserver(polling.PollingEmitter, timeout=30)
    watch = session_watch.RecordWatch(tracker)
    monkeypatch.setattr("watchdog.observers.Observer", lambda: observer)
    delivered = threading.Event()
    release = threading.Event()
    stopping = threading.Event()
    stopped = threading.Event()
    activity: list[str | BaseException] = []
    schedule, unschedule, stop = observer.schedule, observer.unschedule, observer.stop

    def pause() -> None:
        delivered.set()
        assert release.wait()

    def handle_event(event: watchdog.events.DirMovedEvent) -> None:
        try:
            if stop_first:
                pause()
            handle(event)
        except (KeyError, AssertionError) as error:
            activity.append(error)

    def schedule_watch(*args: typing.Any, **kwargs: typing.Any) -> api.ObservedWatch:
        target = schedule(*args, **kwargs)
        if target.path == str(root):
            activity.append("schedule")
            if not stop_first:
                pause()
        return target

    def unschedule_watch(target: api.ObservedWatch) -> None:
        activity.append("unschedule")
        unschedule(target)

    def stop_observer() -> None:
        activity.append("stop")
        stop()
        stopped.set()

    def stop_watch() -> None:
        stopping.set()
        try:
            watch.stop()
        except (RuntimeError, OSError) as error:
            activity.append(error)

    watch.start()
    worker = threading.Thread(target=stop_watch, daemon=True)
    try:
        watches = watch._watches  # noqa: SLF001
        assert watches is not None
        handle = watches.handle
        monkeypatch.setattr(watches, "handle", handle_event)
        monkeypatch.setattr(observer, "schedule", schedule_watch)
        monkeypatch.setattr(observer, "unschedule", unschedule_watch)
        monkeypatch.setattr(observer, "stop", stop_observer)
        ancestor = next(emitter.watch for emitter in observer.emitters if emitter.watch.path == str(tmp_path))
        root.rename(tmp_path / "old")
        incoming = tmp_path / "incoming"
        incoming.mkdir()
        incoming.rename(root)
        observer.event_queue.put((watchdog.events.DirMovedEvent(str(incoming), str(root)), ancestor))
        assert delivered.wait()
        worker.start()
        assert stopping.wait()
        if stop_first:
            assert stopped.wait()
    finally:
        release.set()
        if worker.ident is None:
            watch.stop()
        else:
            worker.join()
    assert not worker.is_alive()

    assert activity == (["stop"] if stop_first else ["unschedule", "schedule", "stop"])
    assert not observer.is_alive()
    assert not observer.emitters
    assert not watch._watches  # noqa: SLF001


def test_summary_index_reuses_saved_results_after_restart(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_watch.RecordSummaryIndex, "_SAVE_INTERVAL_SEC", 0.0)
    cache = tmp_path / "state" / "session-summaries.json"
    stable = _write(tmp_path / "stable.jsonl", [{"type": "user", "cwd": "/a", "message": {"content": "最初"}}])
    changed = _write(tmp_path / "changed.jsonl", [{"type": "user", "cwd": "/b", "message": {"content": "前"}}])
    old_ns = time.time_ns() - 10_000_000_000
    for path in (stable, changed):
        os.utime(path, ns=(old_ns, old_ns))
    first = session_watch.RecordSummaryIndex(cache_path=cache)
    first.begin_scan()
    for path in (stable, changed):
        first.summary(path, "claude")
    first.finish_scan()
    first.display_messages([(stable, "claude"), (changed, "claude")])
    first.begin_scan()
    for path in (stable, changed):
        first.summary(path, "claude")
    first.finish_scan()
    assert cache.is_file()

    _write(changed, [{"type": "user", "cwd": "/c", "message": {"content": "後"}}])
    os.utime(changed, ns=(old_ns + 5_000_000_000, old_ns + 5_000_000_000))
    scanned: list[pathlib.Path] = []
    original = session_scan.scan_record

    def recording(path: pathlib.Path, *args: typing.Any, **kwargs: typing.Any) -> session_scan.RecordScan:
        scanned.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(session_scan, "scan_record", recording)
    second = session_watch.RecordSummaryIndex(cache_path=cache)
    second.begin_scan()
    stable_fields, _ = second.summary(stable, "claude")
    changed_fields, _ = second.summary(changed, "claude")

    assert scanned == [changed]
    assert stable_fields[0] == "/a"
    assert changed_fields[0] == "/c"
    assert second.display_messages([(stable, "claude")])[str(stable)] == "最初"


def test_summary_index_ignores_broken_cache(tmp_path: pathlib.Path) -> None:
    cache = tmp_path / "session-summaries.json"
    cache.write_text("{壊れた", encoding="utf-8")
    record = _write(tmp_path / "r.jsonl", [{"type": "user", "cwd": "/a", "message": {"content": "x"}}])
    index = session_watch.RecordSummaryIndex(cache_path=cache)
    index.begin_scan()
    fields, _ = index.summary(record, "claude")
    assert fields[0] == "/a"


def test_list_changes_separate_appends_from_changes_to_the_listed_set(tmp_path: pathlib.Path) -> None:
    tracker = _tracker(tmp_path, _Collector())
    listed = _write(tmp_path / "claude" / "projects" / "p" / "l.jsonl", [{"type": "user", "message": {"content": "a"}}])
    excluded = _write(tmp_path / "claude" / "projects" / "p" / "e.jsonl", [{"type": "mode"}])
    prime = tracker.begin_listing()
    prime(str(listed), True)
    prime(str(excluded), False)
    assert tracker.take_list_changes() == (True, frozenset())
    assert tracker.take_list_changes() == (False, frozenset())

    tracker.record_changed(listed)
    tracker.record_changed(excluded)
    assert tracker.take_list_changes() == (False, frozenset({str(listed)}))

    _write(excluded, [{"type": "user", "message": {"content": "b"}}], append=True)
    tracker.record_changed(excluded)
    assert tracker.take_list_changes()[0]

    tracker.record_removed(listed)
    assert tracker.take_list_changes()[0]

    prime = tracker.begin_listing()
    tracker.structure_changed()
    assert tracker.take_list_changes() == (True, frozenset())
    prime(str(listed), True)
    tracker.record_changed(listed)
    assert tracker.take_list_changes() == (True, frozenset())
    tracker.stop()
