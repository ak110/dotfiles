import os
import pathlib
import time
import types

import filelock
import pytest

from agent_toolkit._atk.loop import periodic_commands
from agent_toolkit._common import (
    loop_cgroup,
    session_activity,
    session_review,
    session_review_lines,
    state_paths,
    windows_job,
)
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing.review_batch_support import capture_batch_launches, write_pending, write_previous
from agent_toolkit._testing.review_batch_support import observed_week as observed_week

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.fixture(name="periodic_context")
def fixture_periodic_context(tmp_path: pathlib.Path) -> periodic_commands.Context:
    return periodic_commands.Context(tmp_path, "supervisor", 0.0, time.time(), tmp_path)


@pytest.mark.parametrize(
    ("case", "launched"),
    [
        ("未評価の行", 1),
        ("収集の時期", 1),
        ("待つ会話", 1),
        ("何もない", 0),
        ("設定で無効", 0),
        ("前回から6時間以内", 0),
        ("バッチの会話だけ", 0),
        ("起動中", 0),
    ],
)
def test_supervisor_starts_batch_without_any_human_conversation(monkeypatch, periodic_context, case, launched):
    now = time.time()
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    monkeypatch.setattr(session_activity, "host_process", lambda: None)
    session_review.write(state_paths.state_dir() / "process-loop" / "supervisor" / "state.json", {"supervisor_id": "s"})
    with session_review_lines.edit() as ledger:
        ledger["collected_at"] = now - (21600 if case == "収集の時期" else 0)
        if case not in {"収集の時期", "待つ会話", "何もない", "バッチの会話だけ"}:
            session_review_lines.add(ledger, [session_review_lines.Found("気付いた改善点: 遅い", "a2-worker")], now=now)
    if case in {"待つ会話", "バッチの会話だけ"}:
        write_pending("waiting", batch=case == "バッチの会話だけ")
    write_previous(legacy=False, now=now, elapsed=21000 if case == "前回から6時間以内" else 21700)
    calls = capture_batch_launches(monkeypatch)
    if case == "設定で無効":
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    if case == "起動中":
        alive = ProcessIdentity.of(os.getpid())
        assert alive is not None
        session_review.write(
            session_review.directory() / "launches" / f"{'b' * 32}.json",
            {"status": "starting", "mode": "batch", "process": alive.payload()},
        )
    assert not periodic_commands.execute("session-review", periodic_context).handoff
    assert len(calls) == launched


def test_supervisor_hands_over_a_failed_start_before_trying_again(monkeypatch, periodic_context):
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    write_pending("ordinary")
    calls = capture_batch_launches(monkeypatch)
    assert not periodic_commands.execute("session-review", periodic_context).handoff
    [path] = (session_review.directory() / "launches").glob("*.json")
    failed = periodic_commands.execute("session-review", periodic_context)
    assert failed.handoff and str(path.with_suffix(".log")) in failed.text
    assert len(calls) == 1
    assert not periodic_commands.execute("session-review", periodic_context).handoff
    assert len(calls) == 2


@pytest.mark.parametrize("overlap", ["lock", "removed"])
def test_supervisor_waits_for_a_running_batch_without_reporting_a_failure(monkeypatch, periodic_context, overlap):
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    write_pending("ordinary")
    calls = capture_batch_launches(monkeypatch)
    with monkeypatch.context() as running:
        if overlap == "lock":

            def held(**_kwargs):
                raise filelock.Timeout("state.lock")

            running.setattr(session_review, "locked", held)
        else:
            read = session_review.read

            def completed_meanwhile(path):
                if path.parent.name == "pending":
                    raise FileNotFoundError(path)
                return read(path)

            running.setattr(session_review, "read", completed_meanwhile)
        assert not periodic_commands.execute("session-review", periodic_context).handoff
        assert not calls
    assert not periodic_commands.execute("session-review", periodic_context).handoff
    assert len(calls) == 1


@pytest.mark.parametrize("inside", [True, False])
def test_batch_started_by_the_service_leaves_its_cgroup(monkeypatch, periodic_context, inside):
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    monkeypatch.setattr(loop_cgroup, "in_service", lambda _pid: inside)
    write_pending("ordinary")
    commands = []

    def spawn(argv, **_kwargs):
        commands.append(tuple(argv))
        return types.SimpleNamespace(pid=None)

    monkeypatch.setattr(windows_job, "start_independent_process", spawn)
    periodic_commands.execute("session-review", periodic_context)
    [command] = commands
    assert (command[: len(loop_cgroup.SCOPE)] == loop_cgroup.SCOPE) is inside
