import contextlib
import json
import pathlib
import sqlite3

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import delegation_ownership, shared_layout, wait_legacy
from agent_toolkit._testing.agents_wait_support import _short_wait as _short_wait
from agent_toolkit._testing.agents_wait_support import _write_own_status


def _end(session_id: str, body: str) -> dict:
    return {
        "status": "completed",
        "agent_message": body,
        "turn_seq": 1,
        "finalized_at": "2026-12-04T00:00:00+00:00",
        "owner_status_file": "root.json",
        "session_id": session_id,
    }


def _legacy_run(root: str, run_id: str, status: str, state_root: pathlib.Path, *, results=(), notices=()) -> pathlib.Path:
    directory = shared_layout.status_directory(root, state_root) / "wait-results" / "root.json"
    stash = directory / run_id
    for session_id, body in results:
        (stash / "results").mkdir(parents=True, exist_ok=True)
        (stash / "results" / f"{session_id}.json").write_text(json.dumps(_end(session_id, body)), encoding="utf-8")
    for name, session_id, body in notices:
        (stash / "notices").mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "session_id": session_id, "sent_at": "2026-12-04T00:00:00+00:00", "body": body}
        (stash / "notices" / name).write_text(json.dumps(payload), encoding="utf-8")
    run: dict[str, object] = {"run_id": run_id, "targets": [session_id for session_id, _ in results], "status": status}
    if status != "running":
        run |= {"output": "", "exit_code": 0, "stream": "stdout"}
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{run_id}.json").write_text(json.dumps(run), encoding="utf-8")
    (directory / "current.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    return directory


def _legacy_ownership(state_root: pathlib.Path, session_id: str) -> None:
    path = state_root / "agents-server" / "sessions" / "delegation-owners.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "CREATE TABLE ownership (session_id TEXT PRIMARY KEY, owner TEXT NOT NULL, physical_parent TEXT NOT NULL, "
            "source_root TEXT NOT NULL, source_writer TEXT NOT NULL, wait_stashes TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO ownership VALUES(?, ?, ?, ?, ?, ?)",
            (session_id, "root-session", "former-root", "former-root", "root.json", '[["former-root","root.json","run-t"]]'),
        )


def _wait(capsys: pytest.CaptureFixture[str]) -> tuple[int, list[dict]]:
    with pytest.raises(SystemExit) as exited:
        atk.main(["agents", "wait"])
    out = capsys.readouterr().out
    return int(str(exited.value.code)), [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def test_update_announces_undelivered_legacy_runs_once_and_skips_delivered(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [{"session_id": "taken", "status": "running"}])
    own = _legacy_run(
        "root-session",
        "run-a",
        "running",
        tmp_path,
        results=[("taken", "取り出し中の本文")],
        notices=[("taken.20261204T000000000000.0123456789abcdef.json", "taken", "取り出し中の通知")],
    )
    _legacy_run("root-session", "run-b", "published", tmp_path, results=[("published", "公開済みの本文")])
    _legacy_run("root-session", "run-c", "foreground-delivered", tmp_path, results=[("delivered", "案内済みの本文")])
    _legacy_run("root-session", "run-d", "consumed", tmp_path, results=[("consumed", "受領済みの本文")])
    former = _legacy_run("former-root", "run-t", "running", tmp_path, results=[("moved", "移譲前に取り出した本文")])
    _legacy_ownership(tmp_path, "moved")

    code, rows = _wait(capsys)
    assert code == 0
    assert {row["session_id"]: row["status"] for row in rows} == {
        "moved": "completed",
        "published": "completed",
        "taken": "completed",
    }
    bodies = {row["session_id"]: pathlib.Path(row["agent_message_path"]).read_text(encoding="utf-8") for row in rows}
    assert bodies["moved"] == "移譲前に取り出した本文"
    assert [notice["body"] for row in rows if row["session_id"] == "taken" for notice in row["notices"]] == ["取り出し中の通知"]
    assert sorted(path.name for path in own.iterdir()) == ["journal.jsonl", "journal.jsonl.lock"]
    assert not any(former.iterdir())

    code, rows = _wait(capsys)
    assert code == 3
    assert [(row["session_id"], row["status"]) for row in rows] == [("taken", "running")]
    delegation_ownership.move(
        "other", previous="former-root", successor="root-session", source=("former-root", "root.json"), root=tmp_path
    )
    database = tmp_path / "agents-server" / "sessions" / "delegation-owners.sqlite3"
    with contextlib.closing(sqlite3.connect(database)) as connection:
        assert "wait_stashes" not in {row[1] for row in connection.execute("PRAGMA table_info(ownership)")}


def test_sweep_keeps_a_root_whose_legacy_run_is_still_undelivered(tmp_path):
    directory = _legacy_run("root-session", "run-a", "running", tmp_path, results=[("taken", "本文")])
    assert wait_legacy.undelivered(directory / "run-a.json")
    assert not wait_legacy.undelivered(directory / "current.json")
    _legacy_run("root-session", "run-c", "consumed", tmp_path)
    assert not wait_legacy.undelivered(directory / "run-c.json")
