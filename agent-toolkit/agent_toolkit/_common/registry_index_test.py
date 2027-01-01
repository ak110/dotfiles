from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Any

import pytest

from agent_toolkit._common import agents_db, registry_index, session_layout, session_registry
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing import legacy_registry
from agent_toolkit._testing.launch_records_support import add_agent

_SETTLED = time.time() - 3600


def _publish(state_root: pathlib.Path, session_id: str, **kwargs: Any) -> pathlib.Path:
    kwargs.setdefault("state", legacy_registry.PublicationState.RESULT_COMPLETED)
    legacy_registry.publish(session_id, state_root=state_root, **kwargs)
    return session_registry.registry_directory(state_root) / f"{session_id}.json"


def _children(state_root: pathlib.Path) -> list[str]:
    return sorted(registry_index.delegation_children(state_root=state_root)["parent"])


def _settle(*paths: pathlib.Path) -> None:
    for path in paths:
        os.utime(path, (_SETTLED, _SETTLED))


def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    parsed: list[str] = []
    derive = registry_index._derive_record

    def counting(session_id: str, path: pathlib.Path) -> registry_index.Entry | None:
        parsed.append(session_id)
        return derive(session_id, path)

    monkeypatch.setattr(registry_index, "_derive_record", counting)
    return parsed


def test_parent_child_queries_follow_record_rewrites(tmp_path: pathlib.Path) -> None:
    paths = [
        _publish(tmp_path, "child", launcher_session_id="parent"),
        _publish(tmp_path, "grandchild", launcher_session_id="child"),
        _publish(tmp_path, "unrelated", launcher_session_id="other"),
    ]
    _settle(*paths)
    assert _children(tmp_path) == ["child"]
    assert registry_index.delegation_children(state_root=tmp_path) == {
        "parent": ["child"],
        "child": ["grandchild"],
        "other": ["unrelated"],
    }

    paths[2].unlink()
    _publish(tmp_path, "unrelated", launcher_session_id="parent")
    assert _children(tmp_path) == ["child", "unrelated"]


@pytest.mark.parametrize("count", [5, 50])
def test_unchanged_records_are_not_parsed_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    paths = [_publish(tmp_path, f"session-{index}", launcher_session_id="parent") for index in range(count)]
    _settle(*paths)
    parsed = _count_parses(monkeypatch)
    assert len(_children(tmp_path)) == count
    assert len(parsed) == count
    parsed.clear()
    assert len(_children(tmp_path)) == count
    assert registry_index.recorded_server_instances(tmp_path) == set()
    assert not parsed
    _publish(tmp_path, "session-0", launcher_session_id="parent", state=legacy_registry.PublicationState.RESULT_FAILED)
    assert len(_children(tmp_path)) == count
    assert parsed == ["session-0"]


def test_records_are_parsed_again_after_the_parsing_code_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = [_publish(tmp_path, f"session-{index}", launcher_session_id="parent") for index in range(3)]
    _settle(*paths)
    parsed = _count_parses(monkeypatch)
    for _ in range(2):
        assert len(_children(tmp_path)) == 3
    assert sorted(parsed) == ["session-0", "session-1", "session-2"]
    monkeypatch.setattr(registry_index.derived_index, "code_version", lambda _module: "edited")
    parsed.clear()
    for _ in range(2):
        assert len(_children(tmp_path)) == 3
    assert sorted(parsed) == ["session-0", "session-1", "session-2"]


def test_recently_written_record_is_parsed_until_it_settles(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _publish(tmp_path, "fresh", launcher_session_id="parent")
    os.utime(path, (time.time() + 60, time.time() + 60))
    parsed = _count_parses(monkeypatch)
    for _ in range(2):
        assert _children(tmp_path) == ["fresh"]
    assert parsed == ["fresh", "fresh"]
    _settle(path)
    for _ in range(2):
        assert _children(tmp_path) == ["fresh"]
    assert parsed == ["fresh", "fresh", "fresh"]


def test_pending_sessions_follow_states_results_waits_and_ancestors(tmp_path: pathlib.Path) -> None:
    root = "root-session"
    paths = [
        _publish(tmp_path, "running", state=legacy_registry.PublicationState.PENDING_RUNNING, launcher_session_id="lead"),
        _publish(
            tmp_path,
            "stopped-owner",
            state=legacy_registry.PublicationState.RESULT_INTERRUPTED,
            interruption=session_registry.OWNER_SERVER_STOPPED,
        ),
        _publish(tmp_path, "finished", launcher_session_id="idle-parent"),
        _publish(tmp_path, "released"),
        _publish(tmp_path, "lead", launcher_session_id="top"),
        _publish(tmp_path, "uncollected"),
        _publish(tmp_path, "awaited"),
        _publish(tmp_path, "collected"),
    ]
    legacy_registry.release("released", reason="stopped", state_root=tmp_path)
    paths.append(_publish(tmp_path, "claimed"))
    payload = json.loads(paths[-1].read_text(encoding="utf-8"))
    process = ProcessIdentity.of(os.getpid())
    assert process is not None
    payload["resume_claim"] = {"turn_seq": payload["turn_seq"], "processes": [session_registry.process_payload(process)]}
    paths[-1].write_text(json.dumps(payload), encoding="utf-8")
    results = session_layout.results_directory(root, tmp_path)
    results.mkdir(parents=True)
    (results / "uncollected.json").write_text("{}", encoding="utf-8")
    _settle(*session_registry.registry_directory(tmp_path).glob("*.json"))
    expected = {"running", "lead", "top", "stopped-owner", "uncollected", "claimed"}

    assert registry_index.pending_session_ids(tmp_path) == expected
    assert registry_index.pending_session_ids(tmp_path) == expected
    with subprocess.Popen([sys.executable, "-c", "pass"]) as exited:
        gone = ProcessIdentity.of(exited.pid)
    assert gone is not None
    payload["resume_claim"]["processes"] = [session_registry.process_payload(gone)]
    paths[-1].write_text(json.dumps(payload), encoding="utf-8")
    assert registry_index.pending_session_ids(tmp_path) == expected - {"claimed"}


def test_collected_results_share_one_reading_and_notice_later_results(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = session_layout.results_directory("root", tmp_path)
    names = [f"session-{index}" for index in range(5)]
    for name in names:
        _settle(_publish(tmp_path, name))
        markers = session_layout.published_markers_directory(results, name)
        markers.mkdir(parents=True)
        (markers / "1-end").touch()
        _settle(markers / "1-end")
    readings: list[object] = []
    read = registry_index.pending_session_ids
    monkeypatch.setattr(registry_index, "pending_session_ids", lambda root: readings.append(root) or read(root))
    shared = registry_index.CollectedResults(tmp_path)

    assert all(shared.collected(name, 1) for name in names)
    assert len(readings) == 1

    (results / f"{names[0]}.json").write_text("{}", encoding="utf-8")
    (session_layout.published_markers_directory(results, names[0]) / "2-end").touch()
    assert not shared.collected(names[0], 2)


def test_unreadable_and_corrupt_index_are_handled(tmp_path: pathlib.Path) -> None:
    registry = session_registry.registry_directory(tmp_path)
    registry.mkdir(parents=True)
    (registry / "broken.json").write_text(json.dumps({"launcher_session_id": "parent"}), encoding="utf-8")
    (registry / "garbage.json").write_text("{", encoding="utf-8")
    _settle(*registry.glob("*.json"))
    entries = registry_index.entries(tmp_path)
    assert not entries["broken"].readable and entries["broken"].launcher == "parent"
    assert not entries["garbage"].readable
    assert _children(tmp_path) == ["broken"]
    index = tmp_path / "agents-server" / "sessions-index.json"
    saved = json.loads(index.read_text(encoding="utf-8"))
    saved["entries"]["broken"] = [*saved["entries"]["broken"][:3], "too-short"]
    index.write_text(json.dumps(saved), encoding="utf-8")
    assert registry_index.entries(tmp_path)["broken"].launcher == "parent"


def test_a_working_agent_keeps_only_conversations_still_in_use(tmp_path: pathlib.Path) -> None:
    def day(hour: int) -> str:
        return f"2026-10-06T{hour:02}:00:00+09:00"

    orchestrator = [f"z-orchestrator@{day(1)}", *(f"orchestrator-{hour}@{day(hour)}" for hour in (3, 5, 7, 9))]
    add_agent(tmp_path, "a2-orchestrator", day(1), *orchestrator, launcher="supervisor")
    add_agent(tmp_path, "a2-lane", day(4), "lane-1", launcher="supervisor", rerun_caller="a2-orchestrator")
    add_agent(tmp_path, "a2-ended", day(6), "ended-1", launcher="supervisor", rerun_caller="a2-orchestrator")
    with agents_db.connect(tmp_path) as connection:
        connection.execute("UPDATE agents SET state='active' WHERE id<>'a2-ended'")
        connection.execute("UPDATE agents SET state='closed' WHERE id='a2-ended'")

    used = {"orchestrator-9", "orchestrator-7"}
    assert registry_index.pending_conversations(tmp_path) == {*used, "orchestrator-3", "lane-1", "supervisor"}

    with agents_db.connect(tmp_path) as connection:
        connection.execute("UPDATE agents SET state='closed' WHERE id='a2-lane'")
    assert registry_index.pending_conversations(tmp_path) == {*used, "supervisor"}
