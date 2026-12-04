import json
import os
import pathlib
import subprocess
import sys
import time
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    continuation_wait,
    delegation_ownership,
    shared_layout,
    wait_journal,
)
from agent_toolkit._testing import isolation
from agent_toolkit._testing.agents_wait_support import _short_wait as _short_wait
from agent_toolkit._testing.agents_wait_support import _write_own_status

_ROW = {"status": "completed", "agent_message": "本文", "turn_seq": 1, "finalized_at": "2026-12-05T00:00:00+00:00"}
_END_KEY = "end:session-1:1:2026-12-05T00:00:00+00:00"


class _Stopped(Exception):
    pass


def _stop(*_args: object, **_kwargs: object) -> list[int]:
    raise _Stopped


def _publish(results: pathlib.Path, session_id: str, **fields: object) -> pathlib.Path:
    results.mkdir(parents=True, exist_ok=True)
    path = results / f"{session_id}.json"
    path.write_text(json.dumps({**_ROW, "owner_status_file": "root.json", **fields}), encoding="utf-8")
    return path


def _wait(capsys: pytest.CaptureFixture[str]) -> tuple[int, list[dict]]:
    with pytest.raises(SystemExit) as exited:
        atk.main(["agents", "wait"])
    out = capsys.readouterr().out
    return int(str(exited.value.code)), [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def test_announced_result_does_not_end_a_later_wait(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    _publish(wait_environment, "session-1")

    code, rows = _wait(capsys)
    assert code == 0
    assert [(row["session_id"], row["status"]) for row in rows] == [("session-1", "completed")]

    code, rows = _wait(capsys)
    assert code == 3
    assert [(row["session_id"], row["status"]) for row in rows] == [("session-1", "running")]
    entries = wait_journal.entries(wait_journal.journal_path("root-session", "root.json", tmp_path))
    assert [entry["keys"] for entry in entries] == [[_END_KEY]]
    assert pathlib.Path(entries[0]["row"]["agent_message_path"]).read_text(encoding="utf-8") == "本文"


def test_notice_is_announced_once(wait_environment, capsys):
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


def test_wait_stopped_after_the_journal_only_removes_the_original(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    original = _publish(wait_environment, "session-1")
    journal = wait_journal.journal_path("root-session", "root.json", tmp_path)
    wait_journal.append(journal, [([_END_KEY], {"session_id": "session-1"})], recipient=None)

    code, rows = _wait(capsys)
    assert code == 3
    assert [row["status"] for row in rows] == ["running"]
    assert not original.exists()
    assert len(wait_journal.entries(journal)) == 1


def test_wait_stopped_before_the_journal_announces_once(wait_environment, tmp_path, monkeypatch, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    original = _publish(wait_environment, "session-1")
    with monkeypatch.context() as patch:
        patch.setattr(wait_journal, "append", _stop)
        with pytest.raises(_Stopped):
            agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "root-session"}, state_root=tmp_path)
    assert original.exists()

    code, rows = _wait(capsys)
    assert code == 0
    assert [(row["session_id"], row["status"]) for row in rows] == [("session-1", "completed")]
    assert not original.exists()
    assert _wait(capsys)[0] == 3


def test_torn_journal_tail_is_repaired_before_the_next_append(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [{"session_id": "session-1", "status": "running"}])
    _publish(wait_environment, "session-1")
    journal = wait_journal.journal_path("root-session", "root.json", tmp_path)
    journal.parent.mkdir(parents=True)
    # 前回の追記が鍵まで書いて止まった断片。改行が無いため案内済みとして扱わない。  # pyfltr: allow-comment
    journal.write_bytes(f'{{"seq":1,"keys":["{_END_KEY}"],"row":{{"session_id":"sess'.encode())

    code, rows = _wait(capsys)
    assert code == 0
    assert [row["session_id"] for row in rows] == ["session-1"]
    assert [entry["keys"] for entry in wait_journal.entries(journal)] == [[_END_KEY]]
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
    code, rows = _wait(capsys)
    assert code == 10
    assert not rows


def test_successor_receives_a_result_the_stopped_predecessor_did_not_record(wait_environment, tmp_path, monkeypatch, capsys):
    former = shared_layout.results_directory("former-root", tmp_path)
    _write_own_status(former, [{"session_id": "child", "status": "running"}])
    original = _publish(former, "child")
    with monkeypatch.context() as patch:
        patch.setattr(wait_journal, "append", _stop)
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


def test_successor_does_not_repeat_a_result_the_predecessor_recorded(wait_environment, tmp_path, capsys):
    former = shared_layout.results_directory("former-root", tmp_path)
    original = _publish(former, "child")
    wait_journal.append(
        wait_journal.journal_path("former-root", "root.json", tmp_path),
        [([_END_KEY.replace("session-1", "child")], {"session_id": "child"})],
        recipient="former-root",
    )
    delegation_ownership.move(
        "child", previous="former-root", successor="root-session", source=("former-root", "root.json"), root=tmp_path
    )
    _write_own_status(wait_environment, [])

    code, rows = _wait(capsys)
    assert code == 3
    assert [row["status"] for row in rows] == ["running"]
    assert not original.exists()
    assert _wait(capsys) == (10, [])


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
    host_environ: Callable[[], dict[str, str]],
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
        "atk.main(['agents', 'wait'])\n",
        encoding="utf-8",
    )
    environment = host_environ()
    for name in (*isolation.HOME_ENVIRONMENT_NAMES, *isolation.CONFIG_DIRECTORY_ENVIRONMENT_NAMES):
        if name in os.environ:
            environment[name] = os.environ[name]
        else:
            environment.pop(name, None)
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
        time.sleep(3.0)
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


def test_orchestrator_wait_returns_a_child_end_then_waits_for_signals(wait_environment, monkeypatch, capsys):
    from agent_toolkit._atk.wi import process_loop_log  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "root-session")
    _write_own_status(wait_environment, [{"session_id": "lane", "status": "running"}])
    _publish(wait_environment, "lane", agent_message="レーンの結果")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "process-loop", "wait"])
    assert "レーンの結果" in capsys.readouterr().out

    _write_own_status(wait_environment, [])
    process_loop_log.append_instruction("配下が無い間の指示")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "process-loop", "wait"])
    assert "配下が無い間の指示" in capsys.readouterr().out
    assert not process_loop_log.read_instructions()


def test_orchestrator_wait_with_a_quiet_child_returns_at_the_given_timeout(wait_environment, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "root-session")
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 60)
    _write_own_status(wait_environment, [{"session_id": "lane", "status": "running"}])

    started = time.monotonic()
    with pytest.raises(SystemExit, match="3"):
        atk.main(["wi", "process-loop", "wait", "--timeout", "1"])
    elapsed = time.monotonic() - started
    assert 1 <= elapsed < 5
    assert '"session_id":"lane","status":"running"' in capsys.readouterr().out
