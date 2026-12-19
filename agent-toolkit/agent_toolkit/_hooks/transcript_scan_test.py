"""agent-toolkit/agent_toolkit/_hooks/transcript_scan.py のテスト。"""

import collections.abc
import json
import os
import pathlib
import time
import types

import pytest

from agent_toolkit._common import transcript as _transcript
from agent_toolkit._hooks import transcript_scan as _transcript_scan
from agent_toolkit._hooks.transcript_scan import read_transcript_entries_cached
from agent_toolkit._testing.helpers import _write_transcript


def _user_entry(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


class TestReadTranscriptEntriesCached:
    """`read_transcript_entries_cached`の待機・解析の重複回避を検証する。"""

    def test_second_call_with_same_path_reuses_first_result(self, tmp_path: pathlib.Path) -> None:
        _transcript_scan._TRANSCRIPT_ENTRIES_CACHE.clear()
        transcript = _write_transcript(tmp_path, [_user_entry("hello")])

        first = read_transcript_entries_cached(str(transcript))
        transcript.write_text(json.dumps(_user_entry("changed")) + "\n", encoding="utf-8")
        second = read_transcript_entries_cached(str(transcript))

        assert first == [_user_entry("hello")]
        assert second == first

    def test_different_path_invalidates_cache(self, tmp_path: pathlib.Path) -> None:
        _transcript_scan._TRANSCRIPT_ENTRIES_CACHE.clear()
        first_dir, second_dir = tmp_path / "a", tmp_path / "b"
        first_dir.mkdir()
        second_dir.mkdir()
        first_transcript = _write_transcript(first_dir, [_user_entry("first")])
        second_transcript = _write_transcript(second_dir, [_user_entry("second")])

        first_entries = read_transcript_entries_cached(str(first_transcript))
        second_entries = read_transcript_entries_cached(str(second_transcript))

        assert first_entries != second_entries
        assert second_entries == read_transcript_entries_cached(str(second_transcript))


def _assistant(stop_reason: str, *, sidechain: bool = False) -> dict:
    entry: dict = {"type": "assistant", "message": {"role": "assistant", "stop_reason": stop_reason, "content": []}}
    if sidechain:
        entry["isSidechain"] = True
    return entry


def _jsonl(entries: list[dict | str]) -> str:
    return "".join((item if isinstance(item, str) else json.dumps(item)) + "\n" for item in entries)


class _ClockAndReads:
    """待機のpollごとに記録を書き換える操作を挿入し、全量の読取・デコード・行分割の回数を数える。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, steps: list[collections.abc.Callable[[], None]]) -> None:
        self.reads = 0
        self.polls = 0
        self._steps = steps
        original = _transcript.read_transcript_snapshot

        def counting_read(path: str) -> _transcript.TranscriptSnapshot | None:
            self.reads += 1
            return original(path)

        def sleep(_seconds: float) -> None:
            if self.polls < len(self._steps):
                self._steps[self.polls]()
            self.polls += 1

        monkeypatch.setattr(_transcript, "read_transcript_snapshot", counting_read)
        monkeypatch.setattr(_transcript_scan, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=sleep))


@pytest.mark.usefixtures("real_end_turn_wait")
def test_wait_for_end_turn_reads_unchanged_transcript_once(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = tmp_path / "unchanged.jsonl"
    transcript.write_text(_jsonl([_assistant("tool_use"), _assistant("end_turn", sidechain=True), "{broken"]), encoding="utf-8")
    counter = _ClockAndReads(monkeypatch, [])
    _transcript_scan.wait_for_end_turn(str(transcript), timeout=0.2)
    assert counter.polls >= 2
    assert counter.reads == 1


@pytest.mark.parametrize("change", ["append", "same-size", "replace", "shrink"])
@pytest.mark.usefixtures("real_end_turn_wait")
def test_wait_for_end_turn_rereads_after_change(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    transcript = tmp_path / "changed.jsonl"
    pending = (
        _jsonl([_assistant("tool_use"), _assistant("max_tokens")]) if change == "shrink" else _jsonl([_assistant("tool_use")])
    )
    transcript.write_text(pending, encoding="utf-8")

    def apply() -> None:
        if change == "append":
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(_jsonl([_assistant("end_turn")]))
        elif change == "same-size":
            transcript.write_text(pending.replace("tool_use", "end_turn"), encoding="utf-8")
            assert transcript.stat().st_size == len(pending)
        elif change == "replace":
            replacement = tmp_path / "replacement.jsonl"
            replacement.write_text(_jsonl([_assistant("end_turn")]), encoding="utf-8")
            os.replace(replacement, transcript)
        else:
            transcript.write_text(_jsonl([_assistant("end_turn")]), encoding="utf-8")

    counter = _ClockAndReads(monkeypatch, [lambda: None, apply])
    _transcript_scan.wait_for_end_turn(str(transcript), timeout=5)
    assert counter.reads == 2
    assert counter.polls == 2


@pytest.mark.usefixtures("real_end_turn_wait")
def test_wait_for_end_turn_late_arrival_and_timeout(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """即着のend_turnは読取1回で戻り、未到着は上限で戻り、読取失敗は待たずに戻る。"""
    arrived = tmp_path / "arrived.jsonl"
    arrived.write_text(_jsonl([_assistant("end_turn")]), encoding="utf-8")
    counter = _ClockAndReads(monkeypatch, [])
    _transcript_scan.wait_for_end_turn(str(arrived), timeout=5)
    assert (counter.reads, counter.polls) == (1, 0)

    missing = tmp_path / "missing.jsonl"
    _transcript_scan.wait_for_end_turn(str(missing), timeout=5)
    assert counter.polls == 0

    # 不正なUTF-8は行ごとの解釈で空行として読めるため読取失敗に当たらない。
    # statは成功し読取だけが失敗する対象として、ディレクトリを使う。
    unreadable = tmp_path / "unreadable.jsonl"
    unreadable.mkdir()
    _transcript_scan.wait_for_end_turn(str(unreadable), timeout=5)
    assert counter.polls == 0

    pending = tmp_path / "pending.jsonl"
    pending.write_text(_jsonl([_assistant("tool_use")]), encoding="utf-8")
    started = time.monotonic()
    _transcript_scan.wait_for_end_turn(str(pending), timeout=0.1)
    assert time.monotonic() - started >= 0.1


@pytest.mark.parametrize("record_kind", ["claude", "agy", "joined"])
@pytest.mark.usefixtures("real_end_turn_wait")
def test_delivery_reuses_full_flush_snapshot(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, record_kind: str) -> None:
    from agent_toolkit._hooks.delivered_repost_gate import current_turn_delivery

    final = _assistant("end_turn")
    if record_kind == "agy":
        final = {
            "event": "step_update",
            "step_update": {
                "conversation_id": "synthetic",
                "step_index": 1,
                "step_type": "agent_response",
                "state": "DONE",
                "text": "完了",
            },
        }
    encoded = json.dumps(final).encode()
    if record_kind == "joined":
        encoded = b'{"message":"\xe3\x81' + encoded
    path = tmp_path / "delivery.jsonl"
    path.write_bytes(_jsonl([_user_entry("fixture request")]).encode() + encoded + b"\n")
    original = _transcript.read_transcript_snapshot
    total = 0

    def count(path: str) -> _transcript.TranscriptSnapshot | None:
        nonlocal total
        total += 1
        return original(path)

    monkeypatch.setattr(_transcript, "read_transcript_snapshot", count)
    with _transcript_scan.stop_transcript_scope(str(path)):
        entries, delivered = current_turn_delivery(str(path))
        assert entries[-1]["message"]["stop_reason"] == "end_turn"
        assert delivered is None
        assert _transcript_scan.read_stop_entries(str(path)) == entries
    assert total == 1


@pytest.mark.parametrize("initial_reason", ["end_turn", "tool_use"])
@pytest.mark.usefixtures("real_end_turn_wait")
def test_stop_reads_updated_tail_before_using_the_wait_result(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, initial_reason: str
) -> None:
    path = tmp_path / "updated.jsonl"
    path.write_text(_jsonl([_assistant(initial_reason)]), encoding="utf-8")
    final = _assistant("end_turn")
    final["message"]["content"] = [{"type": "text", "text": "new response"}]
    original = _transcript.read_transcript_snapshot
    count = 0

    def after_first_read(path: str) -> _transcript.TranscriptSnapshot | None:
        nonlocal count
        snapshot = original(path)
        count += 1
        if count == 1:
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(_jsonl([final]))
        return snapshot

    monotonic = iter([0.0, 0.3]).__next__
    monkeypatch.setattr(_transcript_scan, "time", types.SimpleNamespace(monotonic=monotonic))
    monkeypatch.setattr(_transcript, "read_transcript_snapshot", after_first_read)
    with _transcript_scan.stop_transcript_scope(str(path)):
        entries = _transcript_scan.read_stop_entries(str(path))
    assert entries[-1] == final
    assert count == 2


@pytest.mark.usefixtures("real_end_turn_wait")
def test_wait_for_end_turn_detects_changed_tail_with_equal_metadata(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rewritten.jsonl"
    before = _jsonl([_assistant("tool_use")])
    after = _jsonl([_assistant("end_turn")])
    path.write_text(before, encoding="utf-8")
    metadata = path.stat()
    assert len(after) == metadata.st_size

    def rewrite() -> None:
        path.write_text(after, encoding="utf-8")
        os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))

    monkeypatch.setattr(
        _transcript, "os", types.SimpleNamespace(stat=lambda _path: metadata, fstat=lambda _fd: metadata, SEEK_END=os.SEEK_END)
    )
    counter = _ClockAndReads(monkeypatch, [rewrite])
    found = _transcript_scan.wait_for_end_turn(str(path), timeout=5)
    assert found is not None
    assert list(found.entries_by_line.values()) == [_assistant("end_turn")]
    assert (counter.reads, counter.polls) == (2, 1)


@pytest.mark.usefixtures("real_end_turn_wait")
def test_stop_observes_replacement_during_the_final_tail_read(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "replacement.jsonl"
    alternative = tmp_path / "new-record.jsonl"
    tail = _jsonl([_user_entry("x" * (64 * 1024)), _assistant("end_turn")])
    path.write_text(_jsonl([_user_entry("old")]) + tail, encoding="utf-8")
    alternative.write_text(_jsonl([_user_entry("new")]) + tail, encoding="utf-8")
    assert path.stat().st_size == alternative.stat().st_size
    file_open = pathlib.Path.open
    opens = 0

    def opening(target: pathlib.Path, *args, **kwargs):
        nonlocal opens
        if target == path:
            opens += 1
            if opens == 3:
                os.replace(alternative, path)
        return file_open(target, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", opening)
    with _transcript_scan.stop_transcript_scope(str(path)):
        entries = _transcript_scan.read_stop_entries(str(path))
    assert entries[0] == _user_entry("new")
    assert opens == 4


@pytest.mark.parametrize("final_read", ["readable", "unreadable"])
@pytest.mark.usefixtures("real_end_turn_wait")
def test_stop_uses_a_fresh_read_when_tail_observation_fails(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, final_read: str
) -> None:
    path = tmp_path / "read-error.jsonl"
    final = _assistant("end_turn")
    path.write_text(_jsonl([_user_entry("fixture"), final]), encoding="utf-8")
    file_open = pathlib.Path.open
    opens = 0

    def opening(target: pathlib.Path, *args, **kwargs):
        nonlocal opens
        if target == path:
            opens += 1
            if opens in {1, 3} or (opens == 4 and final_read == "unreadable"):
                raise OSError("synthetic read failure")
        return file_open(target, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", opening)
    with _transcript_scan.stop_transcript_scope(str(path)):
        entries = _transcript_scan.read_stop_entries(str(path))
    assert entries == ([] if final_read == "unreadable" else [_user_entry("fixture"), final])
    assert opens == 4


@pytest.mark.usefixtures("real_end_turn_wait")
def test_initial_missing_path_uses_the_single_immediate_fallback(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "initially-absent.jsonl"
    first = _assistant("tool_use")

    file_open = pathlib.Path.open
    missing = True

    def report_missing() -> None:
        nonlocal missing
        missing = False
        with file_open(path, "w", encoding="utf-8") as stream:
            stream.write(_jsonl([first]))
        raise FileNotFoundError(path)

    def stat(target: str) -> os.stat_result:
        if missing:
            report_missing()
        return os.stat(target)

    def opening(target: pathlib.Path, *args, **kwargs):
        if target == path and missing:
            report_missing()
        return file_open(target, *args, **kwargs)

    monkeypatch.setattr(_transcript, "os", types.SimpleNamespace(stat=stat, fstat=os.fstat, SEEK_END=os.SEEK_END))
    monkeypatch.setattr(pathlib.Path, "open", opening)

    def deliver() -> None:
        path.write_text(_jsonl([_assistant("end_turn")]), encoding="utf-8")

    counter = _ClockAndReads(monkeypatch, [deliver])
    with _transcript_scan.stop_transcript_scope(str(path)):
        entries = _transcript_scan.read_stop_entries(str(path))
    assert entries == [first]
    assert (counter.reads, counter.polls) == (1, 0)
