import contextlib
import errno
import json
import os
import pathlib
import sqlite3
import threading

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    delegation_ownership,
    progress_evidence_lifecycle,
    retained_results,
    shared_layout,
    wait_journal,
    wait_legacy,
)
from agent_toolkit._common import session_registry
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._testing.agents_wait_support import _short_wait as _short_wait
from agent_toolkit._testing.agents_wait_support import _write_own_status

_WI = "20261204-010000-001.md"


def _end(session_id: str, body: str) -> dict:
    return {
        "status": "completed",
        "agent_message": body,
        "turn_seq": 1,
        "finalized_at": "2026-12-04T00:00:00+00:00",
        "owner_status_file": "root.json",
        "session_id": session_id,
    }


def _legacy_run(
    root: str,
    run_id: str,
    status: str,
    state_root: pathlib.Path,
    *,
    results=(),
    notices=(),
    output: list[dict] | None = None,
) -> pathlib.Path:
    """旧版の待機runと退避物を置く。案内済みのrunの`output`は、旧版が前景へ出した本文抜きの行である。  pyfltr: allow-comment"""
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
        rows = [{"session_id": session_id, "status": "completed"} for session_id, _ in results] if output is None else output
        run |= {
            "output": "\n".join(json.dumps(row, ensure_ascii=False) for row in rows),
            "exit_code": 0,
            "stream": "stdout",
            "result_turns": {row["session_id"]: 1 for row in rows},
        }
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{run_id}.json").write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
    (directory / "current.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    return directory


def _legacy_ownership(state_root: pathlib.Path, session_id: str) -> None:
    path = state_root / "agents-server" / "sessions" / "delegation-owners.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS ownership (session_id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
            "physical_parent TEXT NOT NULL, source_root TEXT NOT NULL, source_writer TEXT NOT NULL, wait_stashes TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO ownership VALUES(?, ?, ?, ?, ?, ?)",
            (session_id, "root-session", "former-root", "former-root", "root.json", '[["former-root","root.json","run-t"]]'),
        )


def _legacy_rows(state_root: pathlib.Path) -> dict[str, tuple]:
    """旧版の読み方（`SELECT *`を6列で展開し、`wait_stashes`をJSONで読む）で所有の行を読む。  pyfltr: allow-comment"""
    path = state_root / "agents-server" / "sessions" / "delegation-owners.sqlite3"
    rows = {}
    with contextlib.closing(sqlite3.connect(path)) as connection:
        for row in connection.execute("SELECT * FROM ownership"):
            session_id, owner, physical_parent, source_root, source_writer, stashes = row
            rows[session_id] = (owner, physical_parent, source_root, source_writer, json.loads(stashes))
    return rows


@pytest.mark.parametrize("first", ["legacy", "current"])
def test_legacy_and_current_versions_share_the_ownership_table(tmp_path, first):
    """更新途中は旧版と新版が同じ所有の表を読み書きする。

    どちらが表を作っても、互いの行を読めて移譲を書ける。  pyfltr: allow-comment
    """
    if first == "legacy":
        _legacy_ownership(tmp_path, "legacy-child")
    delegation_ownership.move(
        "current-child", previous="former-root", successor="root-session", source=("former-root", "root.json"), root=tmp_path
    )
    if first == "current":
        _legacy_ownership(tmp_path, "legacy-child")

    rows = _legacy_rows(tmp_path)
    assert rows["current-child"] == ("root-session", "former-root", "former-root", "root.json", [])
    assert rows["legacy-child"][0] == "root-session"
    assert delegation_ownership.lookup("legacy-child", tmp_path) == delegation_ownership.Transfer(
        "legacy-child", "root-session", "former-root", "former-root", "root.json"
    )
    moved = delegation_ownership.move(
        "legacy-child", previous="root-session", successor="next-root", source=("former-root", "root.json"), root=tmp_path
    )
    assert moved is not None and moved.owner == "next-root"
    assert _legacy_rows(tmp_path)["legacy-child"][0] == "next-root"


def test_ownership_table_without_the_legacy_column_gets_it_back(tmp_path):
    """旧版の列を消した版が書いた表にも列を戻し、旧版が読み書きできるようにする。  pyfltr: allow-comment"""
    path = tmp_path / "agents-server" / "sessions" / "delegation-owners.sqlite3"
    path.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "CREATE TABLE ownership (session_id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
            "physical_parent TEXT NOT NULL, source_root TEXT NOT NULL, source_writer TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO ownership VALUES('dropped', 'root-session', 'former-root', 'former-root', 'root.json')")
    delegation_ownership.move(
        "current-child", previous="former-root", successor="root-session", source=("former-root", "root.json"), root=tmp_path
    )
    _legacy_ownership(tmp_path, "legacy-child")
    assert set(_legacy_rows(tmp_path)) == {"dropped", "current-child", "legacy-child"}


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
    assert not any(own.iterdir())
    assert not any(former.iterdir())

    code, rows = _wait(capsys)
    assert code == 3
    assert [(row["session_id"], row["status"]) for row in rows] == [("taken", "running")]
    delegation_ownership.move(
        "other", previous="former-root", successor="root-session", source=("former-root", "root.json"), root=tmp_path
    )
    assert delegation_ownership.lookup("other", tmp_path) == delegation_ownership.Transfer(
        "other", "root-session", "former-root", "former-root", "root.json"
    )


def test_consumed_run_keeps_the_rows_it_withheld_for_the_successor(wait_environment, tmp_path, capsys):
    """旧版の後続の待機は移譲済みの子の行を出力から除いてrunを`consumed`にした。

    除いた子だけを後任へ1回案内する。  pyfltr: allow-comment
    """
    _write_own_status(wait_environment, [])
    notice = "moved.20261204T000000000000.0123456789abcdef.json"
    _legacy_run(
        "former-root",
        "run-w",
        "consumed",
        tmp_path,
        results=[("kept", "前任へ出力した本文"), ("moved", "除かれた本文")],
        notices=[(notice, "moved", "除かれた通知")],
        output=[{"session_id": "kept", "status": "completed"}],
    )
    _legacy_ownership(tmp_path, "moved")

    code, rows = _wait(capsys)
    assert code == 0
    assert [(row["session_id"], row["status"]) for row in rows] == [("moved", "completed")]
    assert pathlib.Path(rows[0]["agent_message_path"]).read_text(encoding="utf-8") == "除かれた本文"
    assert [item["body"] for item in rows[0]["notices"]] == ["除かれた通知"]
    assert not (shared_layout.results_directory("former-root", tmp_path) / "kept.json").exists()
    assert _wait(capsys) == (10, [])


def test_progress_receipt_saved_before_the_update_stays_valid(tmp_path, monkeypatch):
    monkeypatch.setattr(wait_legacy.state_paths, "state_dir", lambda: tmp_path)
    body = f'<atk-auto source="agents-notify" kind="delivery" from="delegate:worker">\n受領WI: {_WI}\n</atk-auto>'
    receipt = {"recipient": "root-session", "sha256": "0" * 64}
    directory = _legacy_run(
        "root-session",
        "run-p",
        "foreground-delivered",
        tmp_path,
        output=[
            {
                "session_id": "worker",
                "status": "running",
                "agent_message_path": "/managed/worker.md",
                "notices": [{"body": body}],
                wait_journal.SAVED_BODY_RECEIPT_KEY: receipt,
            }
        ],
    )
    run_path = directory / "run-p.json"

    wait_legacy.migrate(tmp_path)

    assert not run_path.exists()
    located = wait_legacy.journal_reference(str(run_path), "worker")
    assert located is not None and located[0] == wait_journal.journal_path("root-session", tmp_path)
    entry = wait_journal.find(*located)
    assert entry is not None
    assert (entry["row"]["turn_seq"], entry["row"][wait_journal.SAVED_BODY_RECEIPT_KEY]) == (1, receipt)
    assert wait_journal.delivered_turns(located[0], {"worker": 1}, "root-session") == {"worker"}
    record = {"progress_receipt": {"wis": {_WI: str(run_path)}}}
    current = session_registry.resolve("worker", state_root=tmp_path)
    assert progress_evidence_lifecycle.read_receipt(record, "worker", current, tmp_path, frozenset({_WI})) == {_WI}
    assert wait_legacy.journal_reference(str(run_path), "other") is None


@pytest.mark.parametrize("unreadable", ["run", "result", "handoff", "notice", "stash"])
def test_unreadable_legacy_original_is_kept_and_announced_after_it_becomes_readable(
    wait_environment, tmp_path, monkeypatch, capsys, unreadable
):
    """移行で読めない（権限・I/O）原本があれば、runと退避物を全て残し、

    読めるようになった次回の移行で案内する。  pyfltr: allow-comment
    """
    _write_own_status(wait_environment, [{"session_id": "taken", "status": "running"}])
    directory = _legacy_run(
        "root-session",
        "run-a",
        "running",
        tmp_path,
        results=[("taken", "取り出し中の本文")],
        notices=[("taken.20261204T000000000000.0123456789abcdef.json", "taken", "取り出し中の通知")],
    )
    stash = directory / "run-a"
    handoff = stash / "handoff-results" / "handed.json"
    handoff.parent.mkdir()
    handoff.write_text(json.dumps({"x": {"received": False, "payload": _end("handed", "移譲中の本文")}}), encoding="utf-8")
    failing = {
        "run": directory / "run-a.json",
        "result": stash / "results" / "taken.json",
        "handoff": handoff,
        "notice": stash / "notices" / "taken.20261204T000000000000.0123456789abcdef.json",
        "stash": stash / "notices",
    }[unreadable]
    read_text, walk = pathlib.Path.read_text, os.walk

    def denied_read(path, *args, **kwargs):
        if path == failing:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return read_text(path, *args, **kwargs)

    def denied_walk(top, *args, onerror=None, **kwargs):
        for directory_path, names, files in walk(top, *args, onerror=onerror, **kwargs):
            if pathlib.Path(directory_path) == failing and onerror is not None:
                onerror(PermissionError(errno.EACCES, "Permission denied", directory_path))
                continue
            yield directory_path, names, files

    with monkeypatch.context() as patch:
        patch.setattr(pathlib.Path, "read_text", denied_read)
        patch.setattr(os, "walk", denied_walk)
        code, rows = _wait(capsys)
    assert code == 3
    assert [(row["session_id"], row["status"]) for row in rows] == [("taken", "running")]
    assert (directory / "run-a.json").exists()
    assert sorted(path.relative_to(stash).as_posix() for path in stash.rglob("*.json")) == [
        "handoff-results/handed.json",
        "notices/taken.20261204T000000000000.0123456789abcdef.json",
        "results/taken.json",
    ]

    code, rows = _wait(capsys)
    assert code == 0
    bodies = {row["session_id"]: pathlib.Path(row["agent_message_path"]).read_text(encoding="utf-8") for row in rows}
    assert bodies == {"handed": "移譲中の本文", "taken": "取り出し中の本文"}
    assert [notice["body"] for row in rows if row["session_id"] == "taken" for notice in row["notices"]] == ["取り出し中の通知"]
    assert not (directory / "run-a.json").exists()
    assert not stash.exists()


def test_migration_removes_the_legacy_handoff_receipts(tmp_path):
    receipts = shared_layout.results_directory("root-session", tmp_path) / "handoff-receipts"
    receipts.mkdir(parents=True)
    (receipts / "child.json").write_text("{}", encoding="utf-8")

    wait_legacy.migrate(tmp_path)

    assert not receipts.exists()


def test_sweep_keeps_a_root_whose_legacy_run_is_still_undelivered(tmp_path):
    directory = _legacy_run("root-session", "run-a", "running", tmp_path, results=[("taken", "本文")])
    assert wait_legacy.undelivered(directory / "run-a.json")
    assert not wait_legacy.undelivered(directory / "current.json")
    _legacy_run("root-session", "run-c", "consumed", tmp_path)
    assert not wait_legacy.undelivered(directory / "run-c.json")
    _legacy_run("root-session", "run-w", "consumed", tmp_path, results=[("moved", "本文")], output=[])
    assert wait_legacy.undelivered(directory / "run-w.json")


def _end_slot(queue: pathlib.Path, payload: dict) -> pathlib.Path:
    """通常名が別の終了で使われている時に、この終了の結果を置く待ち行列のファイル。  pyfltr: allow-comment"""
    end = retained_results.result_end(payload)
    assert end is not None
    return queue / f"{payload['session_id']}.{retained_results._suffix(end)}.json"  # noqa: SLF001


def test_occupied_destination_keeps_the_original_until_the_conflict_is_resolved(wait_environment, tmp_path, capsys, caplog):
    """移行先の通常名を別の終了が使い、今回の終了用のファイルが壊れていれば、保存できないため原本を残す。

    移行先の競合を解消した次回の待機で元の本文を案内する。  pyfltr: allow-comment
    """
    _write_own_status(wait_environment, [{"session_id": "taken", "status": "running"}])
    directory = _legacy_run("root-session", "run-a", "running", tmp_path, results=[("taken", "旧版が取り出した本文")])
    queue = shared_layout.results_directory("root-session", tmp_path)
    queue.mkdir(parents=True, exist_ok=True)
    (queue / "taken.json").write_text(json.dumps(_end("taken", "後の終了") | {"turn_seq": 2}), encoding="utf-8")
    occupied = _end_slot(queue, _end("taken", "旧版が取り出した本文"))
    occupied.write_text("{壊れた", encoding="utf-8")

    wait_legacy.migrate(tmp_path)

    assert (directory / "run-a.json").exists()
    assert (directory / "run-a" / "results" / "taken.json").exists()
    assert str(occupied.with_name("taken.json")) in caplog.text

    occupied.unlink()
    code, rows = _wait(capsys)
    assert code == 0
    bodies = sorted(pathlib.Path(row["agent_message_path"]).read_text(encoding="utf-8") for row in rows)
    assert "旧版が取り出した本文" in bodies
    assert not (directory / "run-a.json").exists()


def test_requeue_result_distinguishes_saved_present_and_blocked(tmp_path):
    payload = _end("taken", "本文")
    assert retained_results.requeue_result("root-session", "taken", payload, tmp_path) is retained_results.Requeue.SAVED
    assert retained_results.requeue_result("root-session", "taken", payload, tmp_path) is retained_results.Requeue.PRESENT
    queue = shared_layout.results_directory("root-session", tmp_path)
    (queue / "taken.json").write_text(json.dumps(payload | {"turn_seq": 2}), encoding="utf-8")
    blocked = _end_slot(queue, payload)
    blocked.write_text("{壊れた", encoding="utf-8")
    assert retained_results.requeue_result("root-session", "taken", payload, tmp_path) is retained_results.Requeue.BLOCKED
    keyless = {"status": "completed", "agent_message": "鍵の無い本文"}
    assert retained_results.requeue_result("root-session", "other", keyless, tmp_path) is retained_results.Requeue.SAVED
    assert retained_results.requeue_result("root-session", "other", keyless, tmp_path) is retained_results.Requeue.PRESENT
    changed = keyless | {"agent_message": "別の本文"}
    assert retained_results.requeue_result("root-session", "other", changed, tmp_path) is retained_results.Requeue.BLOCKED


@pytest.mark.parametrize(
    "malformed",
    [
        {"x": {"payload": _end("handed", "移譲中の本文")}},
        {"x": {"received": "no", "payload": _end("handed", "移譲中の本文")}},
        {"x": {"received": False, "payload": {"agent_message": "移譲中の本文"}}},
        {"x": {"received": False, "payload": _end("handed", "移譲中の本文"), "received_by": 1}},
        {"x": "移譲中の本文"},
        {},
    ],
    ids=["no-received", "received-not-bool", "no-status", "received-by", "entry-not-dict", "empty"],
)
def test_malformed_handoff_snapshot_keeps_the_run_and_reports_the_path(wait_environment, tmp_path, capsys, caplog, malformed):
    """旧版の移譲の退避が旧版の書込側の構造から外れれば、runごと残して診断にパスを出す。  pyfltr: allow-comment"""
    _write_own_status(wait_environment, [])
    directory = _legacy_run("root-session", "run-a", "running", tmp_path)
    handoff = directory / "run-a" / "handoff-results" / "handed.json"
    handoff.parent.mkdir(parents=True)
    handoff.write_text(json.dumps(malformed), encoding="utf-8")

    wait_legacy.migrate(tmp_path)

    assert (directory / "run-a.json").exists()
    assert handoff.exists()
    assert str(handoff) in caplog.text

    handoff.write_text(json.dumps({"x": {"received": False, "payload": _end("handed", "移譲中の本文")}}), encoding="utf-8")
    code, rows = _wait(capsys)
    assert code == 0
    assert [pathlib.Path(row["agent_message_path"]).read_text(encoding="utf-8") for row in rows] == ["移譲中の本文"]
    assert not (directory / "run-a.json").exists()


def test_stashed_result_without_status_keeps_the_run(wait_environment, tmp_path, caplog):
    directory = _legacy_run("root-session", "run-a", "running", tmp_path, results=[("taken", "本文")])
    result = directory / "run-a" / "results" / "taken.json"
    result.write_text(json.dumps({"agent_message": "本文"}), encoding="utf-8")

    wait_legacy.migrate(tmp_path)

    assert (directory / "run-a.json").exists()
    assert result.exists()
    assert str(result) in caplog.text


@pytest.mark.parametrize("pending_root", ["other-root", "root-session"])
def test_orchestrator_wait_reads_its_signal_while_a_legacy_migration_is_pending(
    wait_environment, tmp_path, monkeypatch, capsys, pending_root
):
    """別の会話（`other-root`）か自分のrootの旧版の待機runがロック中で移行を保留しても、

    統括の追加指示を待機中に返す。  pyfltr: allow-comment
    """
    from agent_toolkit._atk.wi import process_loop_log  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "root-session")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    _write_own_status(wait_environment, [])
    _legacy_run(pending_root, "run-x", "running", tmp_path, results=[("other-child", "別の会話の本文")])
    process_loop_log.append_instruction("公開を急ぐ")
    lock_path = shared_layout.status_directory(pending_root, tmp_path) / "wait-locks" / "root.json.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        acquire_lock(lock, blocking=False)
        try:
            with pytest.raises(SystemExit) as exited:
                atk.main(["wi", "process-loop", "wait", "--timeout", "2"])
        finally:
            release_lock(lock)
    assert exited.value.code == 0
    assert "公開を急ぐ" in capsys.readouterr().out
    assert not process_loop_log.read_instructions()


@pytest.mark.parametrize("other_target", [False, True], ids=["only-legacy", "with-other-target"])
def test_wait_retries_a_migration_held_by_lock_contention(wait_environment, tmp_path, monkeypatch, capsys, other_target):
    """旧版のrunの書込主体のロックが待機の開始時に埋まっていれば保留する。

    解放後に同じ待機で移して案内する。  pyfltr: allow-comment
    """
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 10)
    _write_own_status(wait_environment, [{"session_id": "taken", "status": "running"}] if other_target else [])
    former = _legacy_run("former-root", "run-t", "running", tmp_path, results=[("moved", "移譲前に取り出した本文")])
    _legacy_ownership(tmp_path, "moved")
    lock_path = shared_layout.status_directory("former-root", tmp_path) / "wait-locks" / "root.json.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        acquire_lock(lock, blocking=False)
        release = threading.Timer(1.0, release_lock, args=(lock,))
        release.start()
        try:
            code, rows = _wait(capsys)
        finally:
            release.join()
    assert code == 0
    assert [(row["session_id"], pathlib.Path(row["agent_message_path"]).read_text(encoding="utf-8")) for row in rows] == [
        ("moved", "移譲前に取り出した本文")
    ]
    assert not any(former.iterdir())
