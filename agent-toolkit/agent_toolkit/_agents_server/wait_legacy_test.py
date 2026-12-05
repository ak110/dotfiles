import contextlib
import errno
import json
import os
import pathlib
import shutil
import sqlite3
import time

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    delegation_ownership,
    progress_evidence_lifecycle,
    shared_layout,
    shared_sweep,
    wait_journal,
    wait_legacy,
    wait_summary,
)
from agent_toolkit._common import host_homes, session_registry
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
    retain_for_handoff: bool = False,
) -> pathlib.Path:
    """旧版の待機runと退避物を置く。案内済みのrunの`output`は、旧版が前景へ出した本文抜きの行である。

    通知の名前に`<元root>/`を付けると、旧版が別のrootから回収した通知の入れ子の配置になる。  pyfltr: allow-comment
    """
    directory = shared_layout.status_directory(root, state_root) / "wait-results" / "root.json"
    stash = directory / run_id
    for session_id, body in results:
        (stash / "results").mkdir(parents=True, exist_ok=True)
        (stash / "results" / f"{session_id}.json").write_text(json.dumps(_end(session_id, body)), encoding="utf-8")
    for name, session_id, body in notices:
        (stash / "notices" / name).parent.mkdir(parents=True, exist_ok=True)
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
        if retain_for_handoff:
            run["retain_for_handoff"] = True
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{run_id}.json").write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
    (directory / "current.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    return directory


def _legacy_ownership(
    state_root: pathlib.Path,
    session_id: str,
    stashes: tuple[tuple[str, str, str], ...] = (("former-root", "root.json", "run-t"),),
) -> None:
    path = state_root / "agents-server" / "sessions" / "delegation-owners.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS ownership (session_id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
            "physical_parent TEXT NOT NULL, source_root TEXT NOT NULL, source_writer TEXT NOT NULL, wait_stashes TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO ownership VALUES(?, ?, ?, ?, ?, ?)",
            (session_id, "root-session", "former-root", "former-root", "root.json", json.dumps(stashes)),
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


def _files(state_root: pathlib.Path) -> dict[str, bytes]:
    """旧形式のファイル（待機run、退避物、旧版の受領記録）の内容。  pyfltr: allow-comment"""
    base = state_root / "agents-server"
    return {
        path.relative_to(base).as_posix(): path.read_bytes()
        for pattern in ("*/wait-results/**/*", "*/results/handoff-receipts/*")
        for path in base.glob(pattern)
        if path.is_file()
    }


def _delivered(rows: list[dict]) -> set[str]:
    """案内した本文と通知の本文。  pyfltr: allow-comment"""
    bodies = {
        pathlib.Path(row["agent_message_path"]).read_text(encoding="utf-8") for row in rows if "agent_message_path" in row
    }
    return bodies | {notice["body"] for row in rows for notice in row.get("notices") or ()}


def test_update_announces_undelivered_legacy_runs_once_and_skips_delivered(wait_environment, tmp_path, capsys):
    _write_own_status(wait_environment, [{"session_id": "taken", "status": "running"}])
    _legacy_run(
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
    _legacy_run("former-root", "run-t", "running", tmp_path, results=[("moved", "移譲前に取り出した本文")])
    _legacy_ownership(tmp_path, "moved")
    receipts = shared_layout.results_directory("root-session", tmp_path) / "handoff-receipts" / "child.json"
    receipts.parent.mkdir(parents=True)
    receipts.write_text("{}", encoding="utf-8")
    before = _files(tmp_path)

    code, rows = _wait(capsys)
    assert code == 0
    assert {row["session_id"]: row["status"] for row in rows} == {
        "moved": "completed",
        "published": "completed",
        "taken": "completed",
    }
    assert _delivered(rows) == {"移譲前に取り出した本文", "公開済みの本文", "取り出し中の本文", "取り出し中の通知"}
    assert _files(tmp_path) == before

    code, rows = _wait(capsys)
    assert code == 3
    assert [(row["session_id"], row["status"]) for row in rows] == [("taken", "running")]
    assert _files(tmp_path) == before


def test_legacy_successor_wait_still_reads_its_run_after_the_current_wait(wait_environment, tmp_path, capsys):
    """旧版の後続の待機は`current.json`からrun IDを読み、先行のロックの解放後にそのrunを読み直す。

    その間に新版の待機が案内しても、旧版が読むrunと退避物は同じ内容で残る。  pyfltr: allow-comment
    """
    _write_own_status(wait_environment, [])
    directory = _legacy_run("root-session", "run-a", "running", tmp_path, results=[("taken", "取り出し中の本文")])
    run_id = json.loads((directory / "current.json").read_text(encoding="utf-8"))["run_id"]
    before = _files(tmp_path)

    code, rows = _wait(capsys)

    assert code == 0 and _delivered(rows) == {"取り出し中の本文"}
    assert json.loads((directory / f"{run_id}.json").read_text(encoding="utf-8"))["status"] == "running"
    assert (
        json.loads((directory / run_id / "results" / "taken.json").read_text(encoding="utf-8"))["agent_message"]
        == "取り出し中の本文"
    )
    assert _files(tmp_path) == before


def test_twice_handed_off_child_reaches_the_last_recipient_from_the_relay_stash(wait_environment, tmp_path, capsys):
    """旧版でA→B→Cと移譲した子の結果がBの待機runの退避物にだけある時、Cの待機が1回だけ案内する。

    所有の行の`source_root`はAのままで、Bの待機のロックが埋まっていても待たない。  pyfltr: allow-comment
    """
    _write_own_status(wait_environment, [])
    _legacy_run("relay-root", "run-b", "running", tmp_path, results=[("moved", "中継の退避物の本文")])
    # 旧版のB→Cの移譲は、Bの待機の経路にある退避先を所有の行へ足した。  # pyfltr: allow-comment
    _legacy_ownership(tmp_path, "moved", (("former-root", "root.json", "run-t"), ("relay-root", "root.json", "run-b")))
    lock_path = shared_layout.status_directory("relay-root", tmp_path) / "wait-locks" / "root.json.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        acquire_lock(lock, blocking=False)
        try:
            code, rows = _wait(capsys)
            again = _wait(capsys)
        finally:
            release_lock(lock)
    assert code == 0
    assert [(row["session_id"], row["status"]) for row in rows] == [("moved", "completed")]
    assert _delivered(rows) == {"中継の退避物の本文"}
    assert again == (10, [])


def test_orchestrator_wait_reads_its_signal_while_a_preceding_wait_holds_the_lock(
    wait_environment, tmp_path, monkeypatch, capsys
):
    """同じ書込主体の先行する待機（旧版を含む）がロックを持つ間も、統括の追加指示を返す。  pyfltr: allow-comment"""
    from agent_toolkit._atk.wi import process_loop_log  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "root-session")
    _write_own_status(wait_environment, [{"session_id": "taken", "status": "running"}])
    process_loop_log.append_instruction("公開を急ぐ")
    lock_path = shared_layout.status_directory("root-session", tmp_path) / "wait-locks" / "root.json.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        acquire_lock(lock, blocking=False)
        try:
            with pytest.raises(SystemExit) as exited:
                atk.main(["wi", "process-loop", "wait", "--timeout", "30"])
        finally:
            release_lock(lock)
    assert exited.value.code == 0
    assert "公開を急ぐ" in capsys.readouterr().out
    assert not process_loop_log.read_instructions()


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
    assert _delivered(rows) == {"除かれた本文", "除かれた通知"}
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

    route = wait_legacy.Route("root-session", "root.json", "root-session")
    wait_legacy.record_delivered(route, tmp_path)
    wait_legacy.record_delivered(route, tmp_path)

    assert run_path.exists()
    assert len(wait_journal.entries(wait_journal.journal_path("root-session", tmp_path))) == 1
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


def test_progress_receipt_of_a_run_not_copied_yet_is_copied_on_reference(tmp_path, monkeypatch):
    """待機が辿らない経路のrunも、受領の証拠が参照した時に写して読み替える。  pyfltr: allow-comment"""
    monkeypatch.setattr(wait_legacy.state_paths, "state_dir", lambda: tmp_path)
    directory = _legacy_run(
        "elsewhere-root",
        "run-p",
        "foreground-delivered",
        tmp_path,
        output=[{"session_id": "worker", "status": "running", "agent_message_path": "/managed/worker.md"}],
    )
    located = wait_legacy.journal_reference(str(directory / "run-p.json"), "worker")
    assert located is not None and located[0] == wait_journal.journal_path("elsewhere-root", tmp_path)
    assert wait_journal.delivered_turns(located[0], {"worker": 1}, "elsewhere-root") == {"worker"}


@pytest.mark.parametrize("unreadable", ["run", "result", "partial", "handoff", "notice"])
def test_unreadable_or_partial_legacy_file_is_skipped_and_read_again(
    wait_environment, tmp_path, monkeypatch, capsys, unreadable
):
    """読めないか書きかけの旧形式のファイルは案内せず、読めるようになった次の待機で案内する。  pyfltr: allow-comment"""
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
    failing, missing = {
        "run": (directory / "run-a.json", {"取り出し中の本文", "取り出し中の通知", "移譲中の本文"}),
        "result": (stash / "results" / "taken.json", {"取り出し中の本文"}),
        "partial": (stash / "results" / "taken.json", {"取り出し中の本文"}),
        "handoff": (handoff, {"移譲中の本文"}),
        "notice": (stash / "notices" / "taken.20261204T000000000000.0123456789abcdef.json", {"取り出し中の通知"}),
    }[unreadable]
    complete = failing.read_text(encoding="utf-8")
    read_text = pathlib.Path.read_text

    def denied_read(path, *args, **kwargs):
        if path == failing:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if unreadable == "partial":
            failing.write_text(complete[: len(complete) // 2], encoding="utf-8")
        else:
            patch.setattr(pathlib.Path, "read_text", denied_read)
        code, rows = _wait(capsys)
    first = _delivered(rows)
    assert first == {"取り出し中の本文", "取り出し中の通知", "移譲中の本文"} - missing
    assert code == (3 if not first else 0)
    failing.write_text(complete, encoding="utf-8")

    code, rows = _wait(capsys)
    assert code == 0
    assert _delivered(rows) == missing
    assert (directory / "run-a.json").exists() and failing.exists()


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
def test_malformed_handoff_snapshot_is_not_announced_until_it_is_readable(wait_environment, tmp_path, capsys, malformed):
    """旧版の移譲の退避が旧版の書込側の構造から外れれば案内せず、構造が整った次の待機で案内する。  pyfltr: allow-comment"""
    _write_own_status(wait_environment, [])
    directory = _legacy_run("root-session", "run-a", "running", tmp_path)
    handoff = directory / "run-a" / "handoff-results" / "handed.json"
    handoff.parent.mkdir(parents=True)
    handoff.write_text(json.dumps(malformed), encoding="utf-8")

    assert _wait(capsys) == (10, [])
    assert handoff.exists()

    handoff.write_text(json.dumps({"x": {"received": False, "payload": _end("handed", "移譲中の本文")}}), encoding="utf-8")
    code, rows = _wait(capsys)
    assert code == 0
    assert _delivered(rows) == {"移譲中の本文"}
    assert (directory / "run-a.json").exists()


_NOTICE_ID = "20261204T000000000000.0123456789abcdef"


def _printed(owner: str, run_path: pathlib.Path, visible: str) -> None:
    """旧版の待機の出力がセッション記録（Claude Codeのtool_result）に届いた状態を置く。  pyfltr: allow-comment"""
    record = host_homes.claude_config_dir() / "projects" / "project" / f"{owner}.jsonl"
    record.parent.mkdir(parents=True, exist_ok=True)
    content = f"待機結果の保存先: {run_path}\n{visible}"
    entry = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": content}]}}
    with record.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


@pytest.mark.parametrize("received", ["none", "notice", "both"])
def test_handoff_run_printed_without_receipt_is_announced_to_the_successor(wait_environment, tmp_path, capsys, received):
    """旧版が移譲に備えて残した（`retain_for_handoff`の）runは、出力しただけでは受領済みとしない。

    前任のセッション記録に本文と通知の受領の証拠が無いものだけを、後任の待機が案内する。  pyfltr: allow-comment
    """
    _write_own_status(wait_environment, [])
    row = {
        "session_id": "moved",
        "status": "completed",
        "turn_seq": 1,
        "finalized_at": "2026-12-04T00:00:00+00:00",
        "notices": [{"body": "前任へ出した通知", "notice_id": _NOTICE_ID}],
    }
    directory = _legacy_run(
        "former-root",
        "run-w",
        "foreground-delivered",
        tmp_path,
        results=[("moved", "前任へ出した本文")],
        notices=[(f"moved.{_NOTICE_ID}.json", "moved", "前任へ出した通知")],
        output=[row],
        retain_for_handoff=True,
    )
    _legacy_ownership(tmp_path, "moved", (("former-root", "root.json", "run-w"),))
    notice_block = wait_summary.body_block("moved", "前任へ出した通知")
    body = f"{wait_summary.terminal_line(row)}\n{wait_summary.body_block('moved', '前任へ出した本文')}"
    if received != "none":
        _printed("former-root", directory / "run-w.json", notice_block + (body if received == "both" else ""))

    code, rows = _wait(capsys)
    expected = {"none": {"前任へ出した本文", "前任へ出した通知"}, "notice": {"前任へ出した本文"}, "both": set()}[received]
    assert (code, _delivered(rows)) == ((0, expected) if expected else (10, set()))
    assert _wait(capsys) == (10, [])


def test_notice_the_legacy_wait_took_from_another_root_is_announced(wait_environment, tmp_path, capsys):
    """旧版は別のrootから回収した通知を`notices/<元root>/`へ移した。元の通知が消えていても案内する。  pyfltr: allow-comment"""
    _write_own_status(wait_environment, [{"session_id": "taken", "status": "running"}])
    _legacy_run(
        "root-session",
        "run-a",
        "running",
        tmp_path,
        notices=[(f"stranded-root/taken.{_NOTICE_ID}.json", "taken", "別のrootから回収した通知")],
    )

    code, rows = _wait(capsys)
    assert code == 0
    assert _delivered(rows) == {"別のrootから回収した通知"}
    code, rows = _wait(capsys)
    assert not _delivered(rows)


@pytest.mark.parametrize("unreadable", ["run", "result"])
def test_sweep_keeps_a_stale_root_while_a_legacy_file_is_unreadable(
    wait_environment, tmp_path, monkeypatch, capsys, unreadable
):
    """期限切れのrootでも、旧形式のファイルを読めない間は判定不能として残す。読めるようになった待機で案内する。

    pyfltr: allow-comment
    """
    _write_own_status(wait_environment, [])
    directory = _legacy_run("root-session", "run-a", "running", tmp_path, results=[("taken", "読めなかった本文")])
    failing = directory / "run-a.json" if unreadable == "run" else directory / "run-a" / "results" / "taken.json"
    root = shared_layout.status_directory("root-session", tmp_path)
    now = time.time()
    for path in [root, *root.rglob("*")]:
        os.utime(path, (now - 8 * 24 * 60 * 60, now - 8 * 24 * 60 * 60))
    read_text = pathlib.Path.read_text

    def denied_read(path, *args, **kwargs):
        if path == failing:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(pathlib.Path, "read_text", denied_read)
        shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert failing.is_file()

    code, rows = _wait(capsys)
    assert code == 0 and _delivered(rows) == {"読めなかった本文"}


def _listing_fails(monkeypatch, failing: pathlib.Path) -> None:
    """`failing`の列挙だけを権限エラーにし、期限掃引が消す時点で回復させる。  pyfltr: allow-comment"""
    scandir, rmtree = os.scandir, shutil.rmtree
    recovered = False

    def denied(path="."):
        if not recovered and pathlib.Path(os.fsdecode(path)) == failing:
            raise PermissionError(errno.EACCES, "Permission denied", os.fsdecode(path))
        return scandir(path)

    def recovering_rmtree(path):
        nonlocal recovered
        recovered = True
        return rmtree(path)

    monkeypatch.setattr(os, "scandir", denied)
    monkeypatch.setattr(shutil, "rmtree", recovering_rmtree)


@pytest.mark.parametrize("listing", ["runs", "stash", "results"])
def test_sweep_keeps_a_stale_root_while_a_directory_cannot_be_listed(wait_environment, tmp_path, monkeypatch, capsys, listing):
    """列挙できないディレクトリを空と読まず判定不能として残し、掃引の後の待機が本文を受け取る。  pyfltr: allow-comment"""
    _write_own_status(wait_environment, [])
    directory = _legacy_run("root-session", "run-a", "running", tmp_path, results=[("taken", "列挙できなかった本文")])
    root = shared_layout.status_directory("root-session", tmp_path)
    now = time.time()
    for path in [root, *root.rglob("*")]:
        os.utime(path, (now - 8 * 24 * 60 * 60, now - 8 * 24 * 60 * 60))
    failing = {"runs": directory, "stash": directory / "run-a", "results": directory / "run-a" / "results"}[listing]
    with monkeypatch.context() as patch:
        _listing_fails(patch, failing)
        shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert (directory / "run-a" / "results" / "taken.json").is_file()

    code, rows = _wait(capsys)
    assert code == 0 and _delivered(rows) == {"列挙できなかった本文"}


@pytest.mark.parametrize("listing", ["runs", "stash"])
def test_legacy_retention_and_handoff_stashes_are_undecided_while_a_directory_cannot_be_listed(tmp_path, monkeypatch, listing):
    """旧形式の保持の判定と移譲の退避先の列挙は、列挙の失敗を「無い」と扱わない。  pyfltr: allow-comment"""
    directory = _legacy_run("root-session", "run-a", "consumed", tmp_path, results=[("taken", "本文")], output=[])
    failing = {"runs": directory, "stash": directory / "run-a"}[listing]
    with monkeypatch.context() as patch:
        _listing_fails(patch, failing)
        assert wait_legacy.retains("root-session", tmp_path)
        if listing == "runs":
            with pytest.raises(OSError):
                wait_legacy.pending_stashes(("root-session", "root.json"), "taken", tmp_path)
        else:
            assert wait_legacy.pending_stashes(("root-session", "root.json"), "taken", tmp_path) == (
                ("root-session", "root.json", "run-a"),
            )


def _search_denied(monkeypatch, ancestor: pathlib.Path) -> list[bool]:
    """`ancestor`の探索権限が無い状態を作る。配下の存在確認と列挙が権限エラーになる。返り値へ`True`を足すと回復する。

    pyfltr: allow-comment
    """
    recovered: list[bool] = []
    scandir, lstat = os.scandir, os.lstat

    def below(path) -> bool:
        return (
            not recovered
            and pathlib.Path(os.fsdecode(path)).is_relative_to(ancestor)
            and pathlib.Path(os.fsdecode(path)) != ancestor
        )

    def denied_scandir(path="."):
        if below(path):
            raise PermissionError(errno.EACCES, "Permission denied", os.fsdecode(path))
        return scandir(path)

    def denied_lstat(path, *args, **kwargs):
        if below(path):
            raise PermissionError(errno.EACCES, "Permission denied", os.fsdecode(path))
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", denied_scandir)
    monkeypatch.setattr(os, "lstat", denied_lstat)
    return recovered


def test_handoff_stashes_are_undecided_while_an_ancestor_cannot_be_searched(tmp_path, monkeypatch):
    """祖先の探索権限が無く配下の存在を確かめられない時も、退避先の一覧を空と読まず、回復後は退避先を返す。

    pyfltr: allow-comment
    """
    directory = _legacy_run("root-session", "run-a", "running", tmp_path, results=[("taken", "本文")])
    recovered = _search_denied(monkeypatch, directory.parent)
    with pytest.raises(OSError):
        wait_legacy.pending_stashes(("root-session", "root.json"), "taken", tmp_path)
    with pytest.raises(OSError):
        shared_sweep.files_under(directory / "run-a")
    assert wait_legacy.retains("root-session", tmp_path)
    recovered.append(True)
    assert wait_legacy.pending_stashes(("root-session", "root.json"), "taken", tmp_path) == (
        ("root-session", "root.json", "run-a"),
    )


def test_wait_reads_only_its_route_and_the_handed_off_stashes(wait_environment, tmp_path, monkeypatch, capsys):
    """無関係なrootの旧runは読まず、写し済みのrunは記録を読み直さない。  pyfltr: allow-comment"""
    _write_own_status(wait_environment, [])
    for index in range(20):
        _legacy_run(f"other-root-{index:02}", "run-x", "consumed", tmp_path, results=[(f"other-{index:02}", "無関係な本文")])
    for index in range(20):
        _legacy_run("root-session", f"run-{index:02}", "consumed", tmp_path, results=[(f"done-{index:02}", "案内済みの本文")])
    _legacy_run("former-root", "run-t", "running", tmp_path, results=[("moved", "移譲前に取り出した本文")])
    _legacy_ownership(tmp_path, "moved")
    loaded: list[pathlib.Path] = []
    journal_reads: list[pathlib.Path] = []
    load, read = wait_legacy._load, wait_journal.read
    monkeypatch.setattr(wait_legacy, "_load", lambda path: loaded.append(path) or load(path))
    monkeypatch.setattr(wait_journal, "read", lambda path: journal_reads.append(path) or read(path))

    code, rows = _wait(capsys)
    assert code == 0 and _delivered(rows) == {"移譲前に取り出した本文"}
    assert not [path for path in loaded if "other-root-" in str(path)]
    loaded.clear()
    journal_reads.clear()

    assert _wait(capsys) == (10, [])
    assert not [path for path in loaded if "other-root-" in str(path)]
    # 写し済みのrunはrunごとの鍵で除き、runも記録のロックも読み直さない。  # pyfltr: allow-comment
    assert not [path for path in loaded if path.parent.parent.parent.name == "root-session"]
    own_journal = wait_journal.journal_path("root-session", tmp_path)
    assert journal_reads.count(own_journal) <= 2
