import json

import pytest

from agent_toolkit._agents_server import wait_journal


def _items(start: int, count: int) -> list[tuple[list[str], dict]]:
    return [
        ([f"end:s{index}:1:t"], {"session_id": f"s{index}", "status": "completed"}) for index in range(start, start + count)
    ]


def test_compaction_folds_old_keys_and_keeps_them_announced(tmp_path, monkeypatch):
    monkeypatch.setattr(wait_journal, "COMPACT_ENTRIES", 8)
    monkeypatch.setattr(wait_journal, "KEEP_ENTRIES", 3)
    journal = wait_journal.journal_path("root-session", tmp_path)

    for start in range(0, 40, 4):
        seqs = wait_journal.record("root-session", _items(start, 4), recipient="root-session", state_root=tmp_path)

    snapshot = wait_journal.read(journal)
    assert len(snapshot.entries) <= 8
    assert all(f"end:s{index}:1:t" in snapshot for index in range(40))
    assert "end:s40:1:t" not in snapshot
    [newest] = [entry for entry in snapshot.entries if entry["seq"] == seqs[-1]]
    assert newest["row"]["session_id"] == "s39"
    assert [entry["seq"] for entry in snapshot.entries] == sorted(entry["seq"] for entry in snapshot.entries)
    assert wait_journal.record("root-session", _items(0, 1), recipient="root-session", state_root=tmp_path) == []


def test_compaction_bounds_the_bytes_even_when_each_append_is_small(tmp_path, monkeypatch):
    monkeypatch.setattr(wait_journal, "COMPACT_BYTES", 4096)
    monkeypatch.setattr(wait_journal, "KEEP_BYTES", 1024)
    monkeypatch.setattr(wait_journal, "FOLDED_LIMIT", 64)
    journal = wait_journal.journal_path("root-session", tmp_path)

    for start in range(200):
        wait_journal.record("root-session", _items(start, 1), recipient="root-session", state_root=tmp_path)
        assert journal.stat().st_size <= 4096 + 1024

    snapshot = wait_journal.read(journal)
    assert "end:s199:1:t" in snapshot
    assert len(snapshot.folded) <= 64


def test_read_skips_a_tail_cut_inside_a_multibyte_character(tmp_path):
    journal = wait_journal.journal_path("root-session", tmp_path)
    wait_journal.record("root-session", [(["end:a:1:t"], {"status": "完了"})], recipient=None, state_root=tmp_path)
    line = json.dumps({"seq": 2, "keys": ["end:b:1:t"], "row": {"status": "途中"}}, ensure_ascii=False).encode("utf-8")
    with journal.open("ab") as stream:
        stream.write(line[: line.index("途".encode()) + 1])

    snapshot = wait_journal.read(journal)
    assert "end:a:1:t" in snapshot
    assert "end:b:1:t" not in snapshot


def test_lock_held_past_the_deadline_raises_busy(tmp_path):
    with wait_journal.locked("root-session", tmp_path), pytest.raises(wait_journal.Busy):
        wait_journal.record("root-session", _items(0, 1), recipient=None, state_root=tmp_path, deadline=0.0)
