import datetime
import os
import pathlib
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import session_evidence_user_index
import session_review_evidence as evidence
from agent_toolkit._common import derived_index, host_homes, launch_tree, state_paths
from agent_toolkit._testing.session_evidence_support import codex_item, read_jsonl, timestamped_entry, write_jsonl

_TIME = "2026-12-21T12:00:00+00:00"
_ARGS = ["--scan-all", "--user-events", "--user-match-fixed", "候補"]


def test_scan_users_filters_the_same_index_by_time(capsys):
    path = host_homes.claude_config_dir() / "projects/one/a.jsonl"
    end = "2026-12-21T21:01:00+09:00"
    write_jsonl(
        path,
        [
            timestamped_entry(_TIME, "候補1"),
            timestamped_entry("2026-12-21T12:01:00Z", "候補2"),
            timestamped_entry("2026-12-21T12:02:00Z", "候補3"),
            timestamped_entry(None, "候補4"),
        ],
    )
    since = ["--since", _TIME]
    boundary = ["--observation-boundary", end]
    for options, expected in ((since + boundary, ["候補2"]), (since, ["候補2", "候補3"]), (boundary, ["候補1", "候補2"])):
        assert evidence.main(["--scan-all", "--user-events", "--user-match-regex", "候補.", *options]) == 0
        events = read_jsonl(capsys, raw=True)
        assert [e["text"] for e in events if e["kind"] == "user"] == expected
        assert [e["line"] for e in events if e["kind"] == "user-event-undated"] == [4]
        assert events[-1]["count"] == len(expected)
        assert evidence.main(["--scan-all", "--user-events", *options]) == 0
        assert read_jsonl(capsys, raw=True) == events
    assert evidence.main(_ARGS) == 0
    assert read_jsonl(capsys, raw=True)[-1]["count"] == 4


def test_scan_users(capsys, monkeypatch):
    projects = host_homes.claude_config_dir() / "projects"
    home = host_homes.codex_home()
    first = projects / "one/a.jsonl"
    second = projects / "two/b.jsonl"
    archived = home / "archived_sessions/rollout-old.jsonl"
    active = home / "sessions/2026/rollout-now.jsonl"
    question = {"type": "tool_use", "name": "AskUserQuestion", "id": "q"}
    reply = {"type": "tool_result", "tool_use_id": "q", "content": "候補の出力"}
    write_jsonl(
        first, [timestamped_entry(_TIME, "候補1"), timestamped_entry(_TIME, "<task-notification>候補</task-notification>")]
    )
    write_jsonl(
        second,
        [
            {**timestamped_entry(_TIME, "候補の自動試行"), "entrypoint": "sdk-cli", "turnOrigin": "sdk", "promptSource": "sdk"},
            {"type": "assistant", "message": {"role": "assistant", "content": [question]}},
            {
                "type": "user",
                "entrypoint": "sdk-cli",
                "message": {"role": "user", "content": [reply]},
                "toolUseResult": {"answers": {"どれ": "候補2"}},
            },
        ],
    )
    write_jsonl(projects / "one/a/subagents/agent-x.jsonl", [timestamped_entry(_TIME, "候補の委譲")])
    write_jsonl(projects / "two/child.jsonl", [timestamped_entry(_TIME, "候補の依頼")])
    monkeypatch.setattr(launch_tree, "current", lambda: SimpleNamespace(parent={"child": "a"}.get))
    message = codex_item(_TIME, {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "候補3"}]})
    write_jsonl(archived, [message, codex_item(_TIME, {"type": "function_call_output", "output": "候補の出力"})])
    write_jsonl(active, [{"type": "session_meta", "payload": {"source": {"subagent": {}}}}, message])
    write_jsonl(
        home / "sessions/rollout-exec.jsonl",
        [{"type": "session_meta", "payload": {"source": "exec", "originator": "codex_exec"}}, message],
    )
    os.utime(first, (0, 0))
    assert evidence.main(_ARGS) == 0
    events = read_jsonl(capsys, raw=True)
    assert sorted((e["record"], e["text"]) for e in events if e["kind"] == "user") == sorted(
        [(str(first), "候補1"), (str(second), "候補2"), (str(archived), "候補3")]
    )
    assert events[-1]["count"] == 3
    actual = next(e for e in events if e.get("text") == "候補1")["timestamp"]
    assert datetime.datetime.fromisoformat(actual) == datetime.datetime.fromisoformat(_TIME)
    load = session_evidence_user_index._load_records_checked

    def changed(key):
        assert key != str(first)
        return load(key)

    monkeypatch.setattr(session_evidence_user_index, "_load_records_checked", changed)
    archived.unlink()
    write_jsonl(second, [timestamped_entry(_TIME, "別の発話"), timestamped_entry(_TIME, "候補4")])
    write_jsonl(active, [message])
    assert evidence.main(_ARGS) == 0
    assert sorted((e["text"], e["line"]) for e in read_jsonl(capsys) if e["kind"] == "user") == [
        ("候補1", 1),
        ("候補3", 1),
        ("候補4", 2),
    ]
    second.write_text("{", encoding="utf-8")
    assert evidence.main([*_ARGS[:-1], "一致なし"]) == 0
    events = read_jsonl(capsys, raw=True)
    assert events[-1]["count"] == 0
    assert str(projects) in events[-1]["scan_roots"]
    assert any(e["kind"] == "unresolved-record" and e["record"] == str(second) for e in events)


@pytest.mark.parametrize(
    ("module", "rebuilt"),
    [
        ("session_evidence_user_index", True),
        ("session_evidence_user_events", True),
        ("session_evidence_extract_claude", True),
        ("agent_toolkit._common.runtime_inserted", True),
        ("agent_toolkit._common.session_family", True),
        ("agent_toolkit._common.record_rows", True),
        ("agent_toolkit._common.session_record_data", True),
        ("session_evidence_extract_questions", True),
        ("agent_toolkit._common.launch_tree", False),
        ("agent_toolkit._common.next_action", False),
        ("agent_toolkit._common.bash_invocations", False),
        ("agent_toolkit._common.storage_locations", False),
        ("agent_toolkit._atk.lane_records", False),
    ],
)
def test_only_changes_to_extraction_rebuild_the_index(capsys, monkeypatch, module, rebuilt):
    path = host_homes.claude_config_dir() / "projects/one/a.jsonl"
    write_jsonl(path, [timestamped_entry(_TIME, "候補")])
    os.utime(path, (0, 0))
    assert evidence.main(_ARGS) == 0
    load = session_evidence_user_index._load_records_checked
    loaded = []
    monkeypatch.setattr(session_evidence_user_index, "_load_records_checked", lambda key: loaded.append(key) or load(key))
    code = derived_index._executable_code
    source_file = derived_index._module_file(module, pathlib.Path(session_evidence_user_index.__file__).parent)
    assert source_file is not None
    changed = source_file.read_bytes()
    monkeypatch.setattr(
        derived_index, "_executable_code", lambda source: code(source + b"\nCHANGED = 1\n" if source == changed else source)
    )
    derived_index.code_version.cache_clear()
    capsys.readouterr()
    assert evidence.main(_ARGS) == 0
    derived_index.code_version.cache_clear()
    assert read_jsonl(capsys)[-1]["count"] == 1
    assert loaded == ([str(path)] if rebuilt else [])


@pytest.mark.parametrize("args", [_ARGS[:2], ["--scan-all", "--since", _TIME], [*_ARGS, "--grep", "語句"], [*_ARGS[:-1], ""]])
def test_invalid_scan_args(args, capsys):
    assert evidence.main(args) == 2
    assert read_jsonl(capsys)[0]["kind"] == "error"


@pytest.mark.parametrize("operation", ["read", "access", "restore"])
def test_scan_tracks_archiving(capsys, monkeypatch, operation):
    home = host_homes.codex_home()
    path = home / "sessions/2026/11/01/rollout-2026-11-01T01-00-00-12345678-1234-1234-1234-123456789abc.jsonl"
    moved = home / "archived_sessions" / path.name
    moved.parent.mkdir(exist_ok=True, parents=True)
    write_jsonl(
        path, [codex_item(_TIME, {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "候補"}]})]
    )
    load = session_evidence_user_index._load_records_checked
    if operation == "restore":
        path.rename(moved)
        walk = type(path).walk

        def restore(directory, **options):
            yield from walk(directory, **options)
            if directory == home / "sessions":
                moved.rename(path)

        monkeypatch.setattr(type(path), "walk", restore)
        expected = path
    else:
        os.utime(path, (0, 0))
        owner, method = (os, "access") if operation == "access" else (session_evidence_user_index, "_load_records_checked")
        original = getattr(owner, method)

        def move(key, *args, **kwargs):
            if str(key) == str(path) and path.exists():
                path.rename(moved)
            return original(key, *args, **kwargs)

        monkeypatch.setattr(owner, method, move)
        expected = moved
    assert evidence.main(_ARGS) == 0
    rows = read_jsonl(capsys, raw=True)
    assert [e["record"] for e in rows if e["kind"] == "user"] == [str(expected)]
    assert all(e.get("record") != str(path) for e in rows if e["kind"] == "unresolved-record")
    if operation == "read":
        monkeypatch.setattr(session_evidence_user_index, "_load_records_checked", load)
        moved.rename(path)
        assert evidence.main(_ARGS) == 0
        assert [e["record"] for e in read_jsonl(capsys, raw=True) if e["kind"] == "user"] == [str(path)]


def _user_file(monkeypatch):
    path = host_homes.claude_config_dir() / "projects/a.jsonl"
    write_jsonl(path, [timestamped_entry(_TIME, "候補")])
    os.utime(path, (0, 0))
    version = ["a"]
    monkeypatch.setattr(derived_index, "code_version", lambda *args, **kwargs: version[0] * 64)
    monkeypatch.setattr(launch_tree, "current", lambda: None)
    return path, version


def _count(pattern="候補"):
    return session_evidence_user_index.scan_users(re.compile(pattern))[-1]["count"]


def test_alternating_extractions_keep_their_indexes(monkeypatch):
    path, version = _user_file(monkeypatch)
    load = session_evidence_user_index._load_records_checked
    loaded = []
    monkeypatch.setattr(session_evidence_user_index, "_load_records_checked", lambda key: loaded.append(key) or load(key))
    for name in "abcabc":
        version[0] = name
        assert _count() == 1
    assert loaded == [str(path)] * 3


def test_only_unused_indexes_are_removed(monkeypatch):
    _, version = _user_file(monkeypatch)
    for name in "ab":
        version[0] = name
        _count()
    directory = state_paths.state_dir() / "session-review/user-events"
    old = directory.with_suffix(".json")
    old.touch()
    for index in (old, *directory.glob("*.json")):
        os.utime(index, (0, 0))
    _count()
    assert not old.exists()
    assert {path.name for path in directory.iterdir()} == {"b" * 64 + ".json", "b" * 64 + ".lock"}


def test_reading_for_one_extraction_does_not_block_another(monkeypatch):
    _, version = _user_file(monkeypatch)
    _count()
    load = session_evidence_user_index._load_records_checked
    reading = threading.Event()
    answered = threading.Event()

    def read(key):
        reading.set()
        assert answered.wait(30)
        return load(key)

    monkeypatch.setattr(session_evidence_user_index, "_load_records_checked", read)
    version[0] = "b"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_count)
        assert reading.wait(30)
        version[0] = "a"
        try:
            assert pool.submit(_count).result(timeout=30) == 1
        finally:
            answered.set()
        assert first.result() == 1


def test_waiting_query_reuses_finished_read(monkeypatch):
    path = host_homes.claude_config_dir() / "projects/a.jsonl"
    write_jsonl(path, [timestamped_entry(_TIME, "候補")])
    os.utime(path, (0, 0))
    load = session_evidence_user_index._load_records_checked
    loaded = []
    reading = threading.Event()
    waiting = threading.Event()
    lock = session_evidence_user_index.file_lock
    acquire = lock.acquire_until

    def notice(*args, **kwargs):
        if reading.is_set():
            waiting.set()
        acquire(*args, **kwargs)

    def read(key):
        loaded.append(key)
        reading.set()
        assert waiting.wait(30)
        return load(key)

    monkeypatch.setattr(lock, "acquire_until", notice)
    monkeypatch.setattr(session_evidence_user_index, "_load_records_checked", read)
    monkeypatch.setattr(launch_tree, "current", lambda: None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session_evidence_user_index.scan_users, re.compile("候補"))
        assert reading.wait(30)
        second = pool.submit(session_evidence_user_index.scan_users, re.compile("別の語"))
        assert first.result()[-1]["count"] == 1
        assert second.result()[-1]["count"] == 0
    assert loaded == [str(path)]


def test_parallel_read_preserves_users_and_gaps(monkeypatch):
    home = host_homes.codex_home()
    projects = host_homes.claude_config_dir() / "projects"
    keys = []
    for i in range(32):
        path = projects / f"{i}.jsonl"
        write_jsonl(path, [timestamped_entry(_TIME, f"候補{i}")])
        keys.append(str(path))
    path.write_text("{", encoding="utf-8")
    monkeypatch.setattr(os, "process_cpu_count", lambda: 2)
    assert list(session_evidence_user_index._read_many(keys, projects, home)) == [
        session_evidence_user_index._read(key, projects, home) for key in keys
    ]
