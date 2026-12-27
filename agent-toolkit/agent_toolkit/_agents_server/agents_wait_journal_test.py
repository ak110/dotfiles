import contextlib
import errno
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from collections.abc import Generator

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    continuation_wait,
    delegation_ownership,
    retained_results,
    shared_layout,
    wait_journal,
    wait_output,
)
from agent_toolkit._common import file_lock
from agent_toolkit._testing import subprocess_diagnostics
from agent_toolkit._testing.agents_wait_support import _short_wait as _short_wait
from agent_toolkit._testing.agents_wait_support import _write_own_status

_ROW = {"status": "completed", "agent_message": "本文", "turn_seq": 1, "finalized_at": "2026-12-05T00:00:00+00:00"}
_END_KEY = "end:session-1:1:2026-12-05T00:00:00+00:00"


class _Stopped(Exception):
    pass


def _stop(*_args: object, **_kwargs: object) -> None:
    raise _Stopped


def _publish(results: pathlib.Path, session_id: str, **fields: object) -> pathlib.Path:
    results.mkdir(parents=True, exist_ok=True)
    path = results / f"{session_id}.json"
    path.write_text(json.dumps({**_ROW, "owner_status_file": "root.json", **fields}), encoding="utf-8")
    return path


def _wait(capsys: pytest.CaptureFixture[str], *ids: str) -> tuple[int, list[dict]]:
    with pytest.raises(SystemExit) as exited:
        atk.main(["agents", "wait", *ids])
    out = capsys.readouterr().out
    return int(str(exited.value.code)), [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def _wait_as(recipient: str, state_root: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[dict]]:
    code = agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": recipient}, state_root=state_root)
    out = capsys.readouterr().out
    return code, [json.loads(line) for line in out.splitlines() if line.startswith("{")]


@contextlib.contextmanager
def _lock_held_by_another_process(lock: pathlib.Path) -> Generator[None]:
    holder = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import sys, time\n"
            "from agent_toolkit._common.file_lock import acquire_lock\n"
            "stream = open(sys.argv[1], 'a+b')\n"
            "acquire_lock(stream)\n"
            "print('locked', flush=True)\n"
            "time.sleep(60)\n",
            str(lock),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "locked"
        yield
    finally:
        holder.kill()
        holder.communicate()


def _announced(rows: list[dict], session_id: str) -> int:
    return sum(row.get("session_id") == session_id and row.get("status") == "completed" for row in rows)


def test_announced_result_does_not_end_a_later_wait(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    _publish(wait_environment, "session-1")

    code, rows = _wait(capsys)
    assert code == 0
    assert [(row["session_id"], row["status"]) for row in rows] == [("session-1", "completed")]

    code, rows = _wait(capsys)
    assert code == 3
    assert [(row["session_id"], row["status"]) for row in rows] == [("session-1", "running")]
    journal = wait_journal.journal_path("root-session", tmp_path)
    entries = wait_journal.entries(journal)
    assert [entry["keys"] for entry in entries] == [[_END_KEY]]
    assert pathlib.Path(entries[0]["row"]["agent_message_path"]).read_text(encoding="utf-8") == "本文"
    assert "本文" not in journal.read_text(encoding="utf-8")


def test_the_next_action_of_an_end_is_recorded_for_the_supervisor(wait_environment, tmp_path, monkeypatch, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    _publish(wait_environment, "session-1")
    monkeypatch.setattr(continuation_wait, "continuation_wait_seconds", lambda *_args, **_kwargs: 5)

    code, rows = _wait(capsys)
    assert code == 0
    assert rows[0]["next_action"]
    entries = wait_journal.entries(wait_journal.journal_path("root-session", tmp_path))
    assert entries[0]["row"]["next_action"] == rows[0]["next_action"]


def test_failed_end_records_only_the_masked_delivery_diagnostic(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    error = {
        "message": "Codex App Server is not running: token=sk-test-secret-value-1234567890",
        "exceptionType": "RequestNotSentError",
        "requestNotSent": True,
    }
    _publish(wait_environment, "session-1", status="failed", agent_message="", error=error)

    code, rows = _wait(capsys)
    assert code == 0
    assert rows[0]["status"] == "failed"
    journal = wait_journal.journal_path("root-session", tmp_path)
    row = wait_journal.entries(journal)[0]["row"]
    assert row["delivery_diagnostic"] == {"exceptionType": "RequestNotSentError", "requestNotSent": True}
    assert "message" not in row and "sk-test-secret" not in journal.read_text(encoding="utf-8")


def test_notice_is_announced_once_and_its_body_is_not_recorded(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    notices = wait_environment.parent / "notices"
    notices.mkdir(parents=True)
    (notices / "session-1.20261205T000000000000.0123456789abcdef.json").write_text(
        json.dumps({"version": 1, "session_id": "session-1", "sent_at": "2026-12-05T00:00:00+00:00", "body": "途中経過"}),
        encoding="utf-8",
    )

    code, rows = _wait(capsys)
    assert code == 0
    assert [notice["body"] for notice in rows[0]["notices"]] == ["途中経過"]
    assert _wait(capsys)[0] == 3
    journal = wait_journal.journal_path("root-session", tmp_path)
    assert "途中経過" not in journal.read_text(encoding="utf-8")
    recorded = wait_journal.entries(journal)[0]["row"]["notice_path"]
    assert pathlib.Path(recorded).read_text(encoding="utf-8") == "途中経過", "スーパーバイザーが本文を届けられる"
    assert "notice_path" not in rows[0], "呼び出し元への出力は変えない"


def test_wait_stopped_after_the_journal_only_removes_the_original(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    original = _publish(wait_environment, "session-1")
    wait_journal.record("root-session", [([_END_KEY], {"session_id": "session-1"})], recipient=None, state_root=tmp_path)

    code, rows = _wait(capsys)
    assert code == 3
    assert [row["status"] for row in rows] == ["running"]
    assert not original.exists()
    assert len(wait_journal.entries(wait_journal.journal_path("root-session", tmp_path))) == 1


def test_wait_stopped_before_the_output_announces_once(wait_environment, tmp_path, monkeypatch, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    original = _publish(wait_environment, "session-1")
    with monkeypatch.context() as patch:
        patch.setattr(wait_output, "print_rows", _stop)
        with pytest.raises(_Stopped):
            agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "root-session"}, state_root=tmp_path)
    assert original.exists()
    assert not wait_journal.entries(wait_journal.journal_path("root-session", tmp_path))

    code, rows = _wait(capsys)
    assert code == 0
    assert _announced(rows, "session-1") == 1
    assert not original.exists()
    assert _wait(capsys)[0] == 3


def test_wait_stopped_between_the_output_and_the_journal_announces_again(wait_environment, tmp_path, monkeypatch, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    original = _publish(wait_environment, "session-1")
    with monkeypatch.context() as patch:
        patch.setattr(wait_journal.Writer, "flush", _stop)
        with pytest.raises(_Stopped):
            agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "root-session"}, state_root=tmp_path)
    first = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert _announced(first, "session-1") == 1
    assert original.exists()

    code, rows = _wait(capsys)
    assert code == 0
    assert _announced(rows, "session-1") == 1
    assert _wait(capsys)[0] == 3


def test_journal_torn_inside_a_multibyte_character_keeps_complete_lines(wait_environment, tmp_path, capsys):
    _write_own_status(
        wait_environment, [{"session_id": "session-0", "status": "running"}, {"session_id": "session-1", "status": "running"}]
    )
    announced = _publish(wait_environment, "session-0", agent_message="案内済みの本文")
    _publish(wait_environment, "session-1", agent_message="未記録の本文")
    journal = wait_journal.journal_path("root-session", tmp_path)
    wait_journal.record(
        "root-session",
        [([_END_KEY.replace("session-1", "session-0")], {"session_id": "session-0", "status": "完了"})],
        recipient=None,
        state_root=tmp_path,
    )
    torn = json.dumps(
        {"seq": 2, "keys": [_END_KEY], "row": {"session_id": "session-1", "status": "日本語の途中"}}, ensure_ascii=False
    ).encode("utf-8")
    cut = torn.index("途".encode()) + 1
    with journal.open("ab") as stream:
        stream.write(torn[:cut])
    with pytest.raises(UnicodeDecodeError):
        journal.read_bytes().decode("utf-8")

    code, rows = _wait(capsys)
    assert code == 0
    assert [(row["session_id"], row["status"]) for row in rows] == [("session-1", "completed")]
    assert not announced.exists()
    assert [entry["keys"] for entry in wait_journal.entries(journal)][-1] == [_END_KEY]
    assert journal.read_bytes().endswith(b"\n")
    assert _wait(capsys)[0] == 3


def test_transferred_child_is_collected_from_the_source_route_once(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [])
    source = shared_layout.results_directory("former-root", tmp_path)
    _publish(source, "child")
    for child in ("child", "ended-child"):
        delegation_ownership.move(
            child, previous="former", successor="root-session", source=("former-root", "root.json"), root=tmp_path
        )

    code, rows = _wait(capsys)
    assert code == 0
    assert [(row["session_id"], row["status"]) for row in rows] == [("child", "completed")]
    assert wait_journal.entries(wait_journal.journal_path("former-root", tmp_path))
    assert _wait(capsys, "child", "ended-child") == (2, [])
    code, receipts = _wait(capsys, "child")
    assert code == 0 and receipts[0]["agent_message_path"] == rows[0]["agent_message_path"]
    code, rows = _wait(capsys)
    assert code == 10
    assert not rows


def test_only_own_result_counts_as_received(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [])
    wait_journal.record(
        "root-session",
        [([_END_KEY], {"session_id": "session-1", "status": "completed"})],
        recipient="other",
        state_root=tmp_path,
    )
    wait_journal.record(
        "root-session",
        [(["notice:session-1:1"], {"session_id": "session-1", "status": "completed"})],
        recipient="root-session",
        state_root=tmp_path,
    )
    assert _wait(capsys, "session-1") == (2, [])


def test_preceding_wait_collected_both_before_lock_acquisition(wait_environment, monkeypatch, capsys):
    _write_own_status(wait_environment, [])
    for session_id in ("session-1", "session-2"):
        _publish(wait_environment, session_id)

    def collect_first(lock_file, *, blocking):
        monkeypatch.setattr(agents_wait, "acquire_lock", file_lock.acquire_lock)
        code, rows = _wait(capsys, "session-1")
        assert code == 0 and {row["session_id"] for row in rows} == {"session-1", "session-2"}
        file_lock.acquire_lock(lock_file, blocking=blocking)

    monkeypatch.setattr(agents_wait, "acquire_lock", collect_first)
    code, rows = _wait(capsys, "session-2")
    assert code == 0 and rows[0]["status"] == "already_received"
    assert pathlib.Path(rows[0]["agent_message_path"]).read_text(encoding="utf-8") == "本文"


def test_successor_receives_a_result_the_stopped_predecessor_did_not_output(wait_environment, tmp_path, monkeypatch, capsys):
    former = shared_layout.results_directory("former-root", tmp_path)
    _write_own_status(former, [{"session_id": "child", "status": "running"}])
    original = _publish(former, "child")
    with monkeypatch.context() as patch:
        patch.setattr(wait_output, "print_rows", _stop)
        with pytest.raises(_Stopped):
            agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "former-root"}, state_root=tmp_path)
    _write_own_status(former, [])
    delegation_ownership.move(
        "child", previous="former-root", successor="root-session", source=("former-root", "root.json"), root=tmp_path
    )
    _write_own_status(wait_environment, [])

    code, rows = _wait(capsys)
    assert code == 0
    assert [(row["session_id"], row["status"]) for row in rows] == [("child", "completed")]
    assert pathlib.Path(rows[0]["agent_message_path"]).read_text(encoding="utf-8") == "本文"
    assert not original.exists()
    assert _wait(capsys)[0] == 10


def test_transfer_after_the_predecessor_read_announces_once_across_recipients(wait_environment, tmp_path, monkeypatch, capsys):
    former = shared_layout.results_directory("former-root", tmp_path)
    _write_own_status(former, [{"session_id": "child", "status": "running"}])
    original = _publish(former, "child")
    announce = agents_wait._Route.announce

    def transfer_then_announce(route, *args, **kwargs):
        delegation_ownership.move(
            "child", previous="former-root", successor="root-session", source=("former-root", "root.json"), root=tmp_path
        )
        return announce(route, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(agents_wait._Route, "announce", transfer_then_announce)
        predecessor = _wait_as("former-root", tmp_path, capsys)
    assert predecessor[0] == 3
    assert _announced(predecessor[1], "child") == 0
    assert original.exists()
    _write_own_status(former, [])
    _write_own_status(wait_environment, [])

    successor = _wait(capsys)
    assert successor[0] == 0
    assert _announced(successor[1], "child") == 1
    assert _wait(capsys) == (10, [])


def test_second_transfer_after_a_recorded_but_undeleted_result_does_not_repeat_it(
    wait_environment, tmp_path, monkeypatch, capsys
):
    original = _publish(shared_layout.results_directory("former-root", tmp_path), "child")
    source = ("former-root", "root.json")
    delegation_ownership.move("child", previous="former-root", successor="middle", source=source, root=tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(retained_results, "retire_result", _stop)
        with pytest.raises(_Stopped):
            agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "middle"}, state_root=tmp_path)
    middle = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert _announced(middle, "child") == 1
    assert original.exists()
    delegation_ownership.move("child", previous="middle", successor="root-session", source=source, root=tmp_path)
    _write_own_status(wait_environment, [])

    code, rows = _wait(capsys)
    assert _announced(rows, "child") == 0
    assert code in {3, 10}
    assert not original.exists()


@pytest.mark.parametrize("held", ["result", "journal"])
def test_wait_returns_at_the_timeout_while_another_process_holds_a_lock(wait_environment, tmp_path, monkeypatch, capsys, held):
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 1)
    _write_own_status(wait_environment, [{"session_id": "lane", "status": "running"}])
    original = _publish(wait_environment, "lane", agent_message="レーンの結果")
    lock = (
        wait_environment / ".lane.claim.lock"
        if held == "result"
        else wait_journal.journal_path("root-session", tmp_path).with_name("journal.jsonl.lock")
    )
    lock.parent.mkdir(parents=True, exist_ok=True)
    with _lock_held_by_another_process(lock):
        started = time.monotonic()
        with pytest.raises(SystemExit, match="3"):
            atk.main(["agents", "wait"])
        assert time.monotonic() - started >= 1
        assert "レーンの結果" not in capsys.readouterr().out
        assert original.exists()
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])
    assert "レーンの結果" in capsys.readouterr().out


def test_awaiting_reply_is_attached_but_never_ends_the_wait(wait_environment, monkeypatch, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    awaiting = {"session_id": "lane", "status": "awaiting_reply", "next_action": "返答する"}
    monkeypatch.setattr(continuation_wait, "continuation_notices", lambda *_args: [dict(awaiting)])

    code, rows = _wait(capsys)
    assert code == 3
    assert [row["status"] for row in rows] == ["running", "awaiting_reply"]

    _write_own_status(wait_environment, [])
    code, rows = _wait(capsys)
    assert code == 10
    assert [row["status"] for row in rows] == ["awaiting_reply"]


def test_real_wait_blocks_until_a_new_end_arrives(
    wait_environment: pathlib.Path,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_own_status(
        wait_environment, [{"session_id": "session-1", "status": "running"}, {"session_id": "session-2", "status": "running"}]
    )
    _publish(wait_environment, "session-1")
    assert _wait(capsys)[0] == 0
    probe = tmp_path / "wait_probe.py"
    probe.write_text(
        "import pathlib, sys\n"
        "from agent_toolkit import atk\n"
        "from agent_toolkit._common import state_paths\n"
        "state_root = pathlib.Path(sys.argv[1])\n"
        "state_paths.state_dir = lambda: state_root\n"
        "from agent_toolkit._agents_server import agents_wait\n"
        "poll_seconds = agents_wait._poll_seconds\n"
        "def poll(elapsed):\n"
        "    (state_root / 'waiting').touch()\n"
        "    return poll_seconds(elapsed)\n"
        "agents_wait._poll_seconds = poll\n"
        "atk.main(['agents', 'wait'])\n",
        encoding="utf-8",
    )
    environment = dict(os.environ)
    for name in ("AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_DELEGATED_SESSION", "CODEX_THREAD_ID", "CLAUDECODE"):
        environment.pop(name, None)
    environment["CLAUDE_CODE_SESSION_ID"] = "root-session"
    environment["AI_AGENT"] = "1"
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, str(probe), str(tmp_path)],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        deadline = time.monotonic() + 15
        while not (tmp_path / "waiting").exists():
            assert process.poll() is None, process.communicate()
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert process.poll() is None, process.communicate()
        _publish(wait_environment, "session-2", agent_message="新着")
        out, err = process.communicate(timeout=15)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 0, err
    assert "session_id=session-2" in out
    assert "session_id=session-1" not in out
    assert "新着" in out


_CRASH_AFTER_JOURNAL = """
import os, pathlib, sys
from agent_toolkit import atk
from agent_toolkit._agents_server import wait_journal
from agent_toolkit._common import state_paths

state_root = pathlib.Path(sys.argv[1])
state_paths.state_dir = lambda: state_root
flush = wait_journal.Writer.flush


def flush_then_stop(self):
    flush(self)
    os._exit(9)


wait_journal.Writer.flush = flush_then_stop
atk.main(sys.argv[2:])
"""


def _delivered_text(stdout: str) -> str:
    referenced = [
        pathlib.Path(token).read_text(encoding="utf-8")
        for token in re.findall(r"/[^\s\"'`（）、。]+", stdout)
        if pathlib.Path(token).is_file()
    ]
    return "\n".join([stdout, *referenced])


@pytest.mark.parametrize("kind", ["result", "notice"])
def test_cli_wait_stopped_right_after_the_journal_has_already_delivered_the_row(wait_environment, tmp_path, kind):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    if kind == "result":
        original = _publish(wait_environment, "session-1", agent_message="届くべき本文")
    else:
        notices = wait_environment.parent / "notices"
        notices.mkdir(parents=True)
        original = notices / "session-1.20261205T000000000000.0123456789abcdef.json"
        original.write_text(
            json.dumps(
                {"version": 1, "session_id": "session-1", "sent_at": "2026-12-05T00:00:00+00:00", "body": "届くべき本文"}
            ),
            encoding="utf-8",
        )
    environment = {
        **os.environ,
        "CLAUDECODE": "1",
        "CLAUDE_CODE_SESSION_ID": "root-session",
    }
    completed = subprocess_diagnostics.run_with_timeout_diagnostics(
        [sys.executable, "-c", _CRASH_AFTER_JOURNAL, str(tmp_path), "agents", "wait"],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert completed.returncode == 9, completed.stderr
    assert len(wait_journal.entries(wait_journal.journal_path("root-session", tmp_path))) == 1
    assert "session-1" in completed.stdout
    assert "届くべき本文" in _delivered_text(completed.stdout)
    assert original.exists()


def test_windows_lock_contention_on_a_result_keeps_it_for_the_next_wait(wait_environment, monkeypatch, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    original = _publish(wait_environment, "session-1")
    acquire = file_lock._acquire_lock_impl

    def windows_contention(stream, *, blocking):
        if not blocking and pathlib.Path(stream.name).name == ".session-1.claim.lock":
            raise PermissionError(errno.EACCES, "Permission denied")
        acquire(stream, blocking=blocking)

    with monkeypatch.context() as patch:
        patch.setattr(file_lock, "_acquire_lock_impl", windows_contention)
        code, rows = _wait(capsys)
    assert code == 3
    assert [row["status"] for row in rows] == ["running"]
    assert original.exists()

    code, rows = _wait(capsys)
    assert code == 0
    assert _announced(rows, "session-1") == 1


def test_a_locked_journal_of_another_root_does_not_hold_back_free_results(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    own = _publish(wait_environment, "session-1", agent_message="空いている側の本文")
    moved = _publish(shared_layout.results_directory("former-root", tmp_path), "child", agent_message="競合する側の本文")
    delegation_ownership.move(
        "child", previous="former-root", successor="root-session", source=("former-root", "root.json"), root=tmp_path
    )
    lock = wait_journal.journal_path("former-root", tmp_path).with_name("journal.jsonl.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with _lock_held_by_another_process(lock):
        code, rows = _wait(capsys)
        assert code == 0
        assert [(row["session_id"], row["status"]) for row in rows] == [("session-1", "completed")]
        assert not own.exists()
        assert moved.exists()

    code, rows = _wait(capsys)
    assert code == 0
    assert _announced(rows, "child") == 1
    assert not moved.exists()
