"""commandsのwaitの契約を検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
# pylint: disable=protected-access
import argparse
import json
import os
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    commands,
    shared_layout,
    state,
    wait_journal,
    wait_output,
    wait_output_tracking,
    wait_summary,
)
from agent_toolkit._atk import managed_temp, output_file
from agent_toolkit._common import session_activity, session_registry, session_state, state_paths
from agent_toolkit._testing.agents_server_commands_support import _write_root_sessions
from agent_toolkit._testing.agents_wait_support import _short_wait as _short_wait
from agent_toolkit._testing.agents_wait_support import _write_own_status


def _publish(results: pathlib.Path, session_id: str, **fields: Any) -> None:
    results.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": "completed",
        "turn_seq": 1,
        "finalized_at": "2026-12-05T00:00:00+00:00",
        "owner_status_file": "root.json",
        **fields,
    }
    (results / f"{session_id}.json").write_text(json.dumps(payload), encoding="utf-8")


def _summary(output: str) -> list[str]:
    return output.splitlines()


def test_agents_wait_passes_explicit_root_to_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLIの明示ルートを環境変数へ変換せず待機処理へ渡す。"""
    received: list[str | None] = []

    def fake_wait(**kwargs) -> int:
        received.append(kwargs["root_session_id"])
        return 0

    monkeypatch.setattr(commands.agents_wait, "wait_for_result", fake_wait)

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait", "--root-session-id", "mcp-root"])

    assert received == ["mcp-root"]


@pytest.mark.parametrize("terminal", [False, True])
def test_delivered_progress_receipt_keeps_only_the_relevant_reference(
    wait_environment, tmp_path, monkeypatch, capsys, terminal
):
    sid = "root-session"
    worker = "lane-worker"
    child = "non-main-child"
    wi = "20261129-040120-001.md"
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)
    assert session_state.update_state(
        sid,
        lambda value: {
            **value,
            "agents_server_sessions": {worker: {"owner_agent_id": "main"}, child: {"owner_agent_id": "child"}},
        },
    )
    _write_own_status(
        wait_environment, [{"session_id": worker, "status": "running"}, {"session_id": child, "status": "running"}]
    )
    notices = wait_environment.parent / "notices"
    notices.mkdir(parents=True, exist_ok=True)
    counter = iter(range(1, 100))

    def notice(session, text):
        (notices / f"{session}.{next(counter)}.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "session_id": session,
                    "sent_at": "2026-12-05T00:00:00Z",
                    "body": f'<atk-auto source="agents-notify" kind="delivery" from="delegate:{session}">\n{text}\n</atk-auto>',
                }
            ),
            encoding="utf-8",
        )

    def run_wait():
        with pytest.raises(SystemExit) as exited:
            atk.main(["agents", "wait"])
        return int(str(exited.value.code))

    plan = f"計画検査完了  \n計画ファイル: {tmp_path / 'plan.md'}\n統合区分: マージあり\nAWI: {wi}"
    if terminal:
        _publish(wait_environment, worker, agent_message=plan)
    else:
        notice(worker, plan)
    notice(child, plan)
    assert run_wait() == 0
    assert "通知本文ファイル:" in capsys.readouterr().out
    journal = wait_journal.journal_path(sid, "root.json", tmp_path)
    entries = wait_journal.entries(journal)
    seq = next(
        entry["seq"]
        for entry in entries
        if entry["row"]["session_id"] == worker and (entry["row"].get("status") == "completed") == terminal
    )
    retained = {
        worker: {"owner_agent_id": "main", "progress_receipt": {"wis": {wi: wait_journal.reference(journal, seq)}}},
        child: {"owner_agent_id": "child"},
    }
    assert session_state.read_state(sid)["agents_server_sessions"] == retained
    notice(worker, "別作業の進捗")
    run_wait()
    assert session_state.read_state(sid)["agents_server_sessions"] == retained


@pytest.mark.usefixtures("session_environment")
def test_agents_wait_without_target_returns_no_empty_saved_summary(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """待機対象の無い非0終了では、標準出力へ空の保存先と行数を返さず、生成した保存先の領域も残さない。

    空の要約を返すと、呼び出し元はヘルプが示す対象不在の動作と異なる出力を受け取り、
    読む結果の無いファイルを開いてから委譲元の応答の確認へ進む。
    """
    root = shared_layout.status_directory("root-session", tmp_path) / "root.json"
    document = json.loads(root.read_text(encoding="utf-8"))
    document["sessions"] = []
    root.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))

    with pytest.raises(SystemExit) as raised:
        atk.main(["agents", "wait"])

    captured = capsys.readouterr()
    assert raised.value.code == 10
    assert not captured.out
    assert "待機対象の登録が0件" in captured.err
    assert not managed_temp.list_managed_temp("atk-output")


@pytest.mark.usefixtures("session_environment")
def test_agents_wait_writes_summary_directly_with_one_body_file(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """短い回収結果は要約を標準出力へ直接書き、本文はセッションのmanaged-tempの`agents-wait/<session_id>.md`だけが持つ。

    出力の保存物と記録へ本文を重ねると、同じ本文の複製が待機のたびに増える。  pyfltr: allow-comment
    """
    results = shared_layout.results_directory("root-session", tmp_path)
    results.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": "completed",
        "owner_status_file": "root.json",
        "agent_message": "完了\n\n- 詳細は`報告.md`",
        "session": {"session_id": "session-1", "label": "調査レーンA"},
    }
    (results / "session-1.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    output_lines = _summary(capsys.readouterr().out)
    body_path = managed_temp.session_temp_path("root-session") / "agents-wait" / "session-1.md"
    assert output_lines == [
        "終了: 1件",
        f"終了行: session_id=session-1 label=調査レーンA status=completed agent_message_path={body_path}",
        "本文開始: session_id=session-1",
        "完了",
        "",
        "- 詳細は`報告.md`",
        "本文終了: session_id=session-1",
    ]
    assert body_path.read_text(encoding="utf-8") == payload["agent_message"]
    assert not managed_temp.list_managed_temp("atk-output")
    session_area = managed_temp.session_temp_path("root-session")
    assert sorted(path.name for path in session_area.iterdir()) == ["agents-wait"]
    journal = wait_journal.journal_path("root-session", "root.json", tmp_path)
    assert wait_journal.entries(journal)
    assert payload["agent_message"] not in journal.read_text(encoding="utf-8")


@pytest.mark.usefixtures("session_environment")
def test_agents_wait_omits_long_body_and_keeps_collection_readable(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
    results = shared_layout.results_directory("root-session", tmp_path)
    results.mkdir(parents=True, exist_ok=True)
    long_message = "完了報告" * 5000
    (results / "session-1.json").write_text(
        json.dumps(
            {"status": "completed", "owner_status_file": "root.json", "agent_message": long_message}, ensure_ascii=False
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    output = capsys.readouterr().out
    terminal_line, terminal_row = _summary(output)
    assert terminal_line == "終了: 1件"
    assert terminal_row.startswith("終了行: session_id=session-1 label=調査レーン status=completed agent_message_path=")
    body = pathlib.Path(terminal_row.split("agent_message_path=", 1)[1].split(" ", 1)[0])
    assert body.read_text(encoding="utf-8") == long_message
    assert not managed_temp.list_managed_temp("atk-output")

    session = state.SessionState("parent-1", "/tmp")
    wait_output_tracking.consume_claude_agents_server_message(
        session,
        {"content": [{"id": "toolu_1", "name": "mcp__agents_server__start", "input": {"mode": "explore", "prompt": "調査"}}]},
    )
    wait_output_tracking.consume_claude_agents_server_message(
        session, {"content": [{"tool_use_id": "toolu_1", "content": {"session_id": "session-1", "status": "running"}}]}
    )
    wait_output_tracking.consume_claude_agents_server_message(
        session, {"content": [{"id": "toolu_2", "name": "Bash", "input": {"command": "atk agents wait"}}]}
    )
    wait_output_tracking.consume_claude_agents_server_message(
        session, {"content": [{"tool_use_id": "toolu_2", "content": output}]}
    )
    assert not session.live_child_session_ids


@pytest.mark.usefixtures("session_environment")
def test_agents_wait_writes_notice_summary_and_running_line(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """通知だけの待機では、送信元と通知件数と本文に続け、通知を除いた`status: running`の行を返す。"""
    notices = shared_layout.notices_directory("root-session", tmp_path)
    notices.mkdir(parents=True)
    (notices / "session-1.1.json").write_text(
        json.dumps({"version": 1, "session_id": "session-1", "sent_at": "2026-09-28T00:00:00Z", "body": "警告"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    output_lines = _summary(capsys.readouterr().out)
    notice_line = output_lines.pop(1)
    assert notice_line.startswith("通知本文ファイル: ")
    assert pathlib.Path(notice_line.removeprefix("通知本文ファイル: ")).read_text(encoding="utf-8") == (
        "本文開始: session_id=session-1\n警告\n本文終了: session_id=session-1\n"
    )
    assert output_lines[:4] == [
        "通知: 1件（session_id: session-1）",
        "本文開始: session_id=session-1",
        "警告",
        "本文終了: session_id=session-1",
    ]
    running = json.loads(output_lines[4])
    assert running["session_id"] == "session-1" and running["status"] == "running"
    assert "notices" not in running
    assert len(output_lines) == 5


@pytest.mark.usefixtures("session_environment")
def test_agents_wait_writes_notice_and_terminal_summary(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    results = shared_layout.results_directory("root-session", tmp_path)
    results.mkdir(parents=True)
    (results / "session-1.json").write_text(
        json.dumps({"status": "completed", "owner_status_file": "root.json", "agent_message": "完了"}),
        encoding="utf-8",
    )
    notices = shared_layout.notices_directory("root-session", tmp_path)
    notices.mkdir(parents=True)
    for sequence in (1, 2):
        (notices / f"session-1.{sequence}.json").write_text(
            json.dumps({"version": 1, "session_id": "session-1", "sent_at": "2026-09-28T00:00:00Z", "body": f"通知{sequence}"}),
            encoding="utf-8",
        )
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    body_directory = managed_temp.session_temp_path("root-session") / "agents-wait"
    body_path = body_directory / "session-1.md"
    assert _summary(capsys.readouterr().out) == [
        "通知: 2件（session_id: session-1）",
        f"通知本文ファイル: {body_directory / 'notices.md'}",
        "本文開始: session_id=session-1",
        "通知1",
        "本文終了: session_id=session-1",
        "本文開始: session_id=session-1",
        "通知2",
        "本文終了: session_id=session-1",
        "終了: 1件",
        f"終了行: session_id=session-1 label=調査レーン status=completed agent_message_path={body_path}",
        "本文開始: session_id=session-1",
        "完了",
        "本文終了: session_id=session-1",
    ]


@pytest.mark.parametrize(
    ("error", "suffix"),
    [
        pytest.param(None, "", id="no-record"),
        pytest.param({"message": "失敗"}, ' error={"message":"失敗"}', id="other-error"),
        # 自動再開を消費した後のturnの終了が残った子sessionを記録した結果（`codex.py`の`turn/completed`）。
        # 再開したturnの最終の結果であり、待機表明と取り違えさせない。
        pytest.param(
            {"unobservedSessions": ["child-1"]},
            ' error={"unobservedSessions":["child-1"]}',
            id="resumed-turn-with-unobserved-child",
        ),
        pytest.param(
            {"unfinishedBackgroundTasks": ["buaqxv1xf"], "unobservedSessions": ["child-1"], "heldResultFinalized": True},
            ' error={"unfinishedBackgroundTasks":["buaqxv1xf"],"unobservedSessions":["child-1"],"heldResultFinalized":true}'
            " unfinished_waits=2",
            id="remaining-targets",
        ),
        pytest.param(
            {"heldResultFinalized": True},
            ' error={"heldResultFinalized":true} unfinished_waits=0',
            id="finalized-without-remaining-targets",
        ),
    ],
)
@pytest.mark.usefixtures("session_environment")
def test_agents_wait_terminal_line_marks_result_finalized_with_remaining_waits(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    error: dict[str, Any] | None,
    suffix: str,
) -> None:
    """待機対象が残ったまま確定した結果は、終了行だけから再開したturnの結果でないと分かる。

    委譲元は結果本文のファイルと終了行だけを読んで次の操作を選ぶため、終了行へ残す。
    """
    results = shared_layout.results_directory("root-session", tmp_path)
    results.mkdir(parents=True)
    payload: dict[str, Any] = {"status": "completed", "owner_status_file": "root.json", "agent_message": "待機中: buaqxv1xf"}
    if error is not None:
        payload["error"] = error
    (results / "session-1.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    body_path = managed_temp.session_temp_path("root-session") / "agents-wait" / "session-1.md"
    line = _summary(capsys.readouterr().out)[1]
    if (error or {}).get("heldResultFinalized"):
        expected = " next_action=これは再開したturnの結果ではなく待機表明。`show`で現在のturnと待機対象の状態を確かめる"
        assert expected in line
        line = line.replace(expected, "")
    elif (error or {}).get("unobservedSessions"):
        expected = (
            ' next_action="未回収の子は`unobservedSessions`にある。agents_serverの子の結果が必要なら、'
            '`send_message`で元の委譲先に`atk agents wait`での回収を依頼する"'
        )
        assert expected in line
        line = line.replace(expected, "")
    assert line == (f"終了行: session_id=session-1 label=調査レーン status=completed agent_message_path={body_path}{suffix}")


@pytest.mark.parametrize(("excess", "shown"), [pytest.param(0, True, id="at-limit"), pytest.param(1, False, id="over-limit")])
def test_wait_summary_budget_covers_whole_output(tmp_path: pathlib.Path, excess: int, shown: bool) -> None:
    body_path = tmp_path / "body.md"
    terminal_line = f"終了行: session_id=session-1 label=なし status=completed agent_message_path={body_path}"

    fixed = f"終了: 1件\n{terminal_line}\n本文開始: session_id=session-1\n\n本文終了: session_id=session-1\n"
    body = "x" * (wait_summary.BODY_BUDGET_BYTES - len(fixed.encode("utf-8")) + excess)
    body_path.write_text(body, encoding="utf-8")

    output = wait_summary.render([{"session_id": "session-1", "status": "completed", "agent_message_path": str(body_path)}])

    assert output.splitlines()[:2] == ["終了: 1件", terminal_line]
    assert (body in output) is shown
    assert len(output.encode("utf-8")) <= wait_summary.BODY_BUDGET_BYTES
    assert wait_summary.BODY_BUDGET_BYTES == output_file.AUTO_SAVE_THRESHOLD_BYTES


def test_wait_public_output_reserves_running_rows_within_limit(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    body_path = tmp_path / "body.md"
    terminal_line = f"終了行: session_id=session-1 label=なし status=completed agent_message_path={body_path}"
    rows: list[dict[str, Any]] = [
        {"session_id": "session-1", "status": "completed", "agent_message_path": str(body_path)},
        {"session_id": "session-2", "status": "running", "label": "別の担当", "notices": [{"body": "n"}]},
    ]
    body_path.write_text("", encoding="utf-8")
    fixed_size = len(wait_summary.render(rows).encode("utf-8")) + 1
    body_path.write_text("x" * (wait_summary.BODY_BUDGET_BYTES - fixed_size), encoding="utf-8")
    assert len(wait_summary.render(rows).encode("utf-8")) == wait_summary.BODY_BUDGET_BYTES

    wait_output.print_rows(rows, journal=None)

    output = capsys.readouterr().out
    assert terminal_line in output.splitlines()
    assert '"session_id":"session-2"' in output
    assert len(output.encode("utf-8")) <= wait_summary.BODY_BUDGET_BYTES


@pytest.mark.usefixtures("session_environment")
def test_agents_wait_is_not_resaved_with_stderr(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    summary = "終了: 1件\n" + "x" * (output_file.AUTO_SAVE_THRESHOLD_BYTES - len("終了: 1件\n".encode()) - 1) + "\n"

    def fake_wait(**_kwargs) -> int:
        print(summary, end="")
        print("警告", file=sys.stderr)
        return 0

    monkeypatch.setattr(commands.agents_wait, "wait_for_result", fake_wait)
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "wait"])

    captured = capsys.readouterr()
    assert captured.out == summary
    assert "警告" not in captured.err
    saved = pathlib.Path(captured.err.split("標準エラー保存先: ", 1)[1].split("\n", 1)[0])
    assert saved.read_text(encoding="utf-8") == "警告\n"


def test_wait_summary_shows_notice_file_and_bodies_within_limit(tmp_path: pathlib.Path) -> None:
    notices_path = tmp_path / "notices.md"
    long_body = "通" * wait_summary.BODY_BUDGET_BYTES
    rows: list[dict[str, Any]] = [
        {
            "session_id": "session-1",
            "status": "running",
            "notices": [{"body": long_body}, {"body": "短い通知"}],
        },
    ]

    assert wait_summary.render(rows, notices_reference=f"通知本文ファイル: {notices_path}").splitlines() == [
        "通知: 2件（session_id: session-1）",
        f"通知本文ファイル: {notices_path}",
        "本文開始: session_id=session-1",
        "短い通知",
        "本文終了: session_id=session-1",
    ]
    assert "短い通知" in wait_summary.notice_text(rows)
    assert long_body in wait_summary.notice_text(rows)


@pytest.mark.parametrize("count", [pytest.param(0, id="none"), pytest.param(1, id="one"), pytest.param(301, id="many")])
def test_wait_summary_required_lines_do_not_grow_with_notices(tmp_path: pathlib.Path, count: int) -> None:
    body_path = tmp_path / "body.md"
    rows: list[dict[str, Any]] = [
        {"session_id": "session-1", "status": "completed", "agent_message_path": str(body_path)},
        {"session_id": "session-2", "status": "running", "notices": [{"body": f"通知{index}" * 40} for index in range(count)]},
    ]
    body_path.write_text("", encoding="utf-8")
    without_body = len(
        wait_summary.render(rows, notices_reference=f"通知本文ファイル: {tmp_path / 'notices.md'}").encode("utf-8")
    )
    body_path.write_text("x" * (wait_summary.BODY_BUDGET_BYTES - without_body - 1), encoding="utf-8")

    output = wait_summary.render(rows, notices_reference=f"通知本文ファイル: {tmp_path / 'notices.md'}")

    assert len(output.encode("utf-8")) <= wait_summary.BODY_BUDGET_BYTES
    assert f"終了行: session_id=session-1 label=なし status=completed agent_message_path={body_path}" in output
    assert output.count("通知本文ファイル: ") == (1 if count else 0)


@pytest.mark.parametrize(
    ("with_run", "run_name"),
    [
        pytest.param(True, "journal.jsonl", id="journal"),
        pytest.param(True, "空白 と ' を含む journal.jsonl", id="journal-with-quotes"),
        pytest.param(False, "", id="no-journal"),
    ],
)
def test_wait_public_output_when_notice_file_cannot_be_written(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, with_run: bool, run_name: str
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")

    def fail_write(*_args: Any, **_kwargs: Any) -> pathlib.Path:
        raise OSError("容量不足")

    monkeypatch.setattr(wait_output.BodyFileWriter, "write", fail_write)
    long_body = "通" * wait_summary.BODY_BUDGET_BYTES
    rows = [
        {"session_id": "session-1", "status": "completed", "agent_message_path": str(tmp_path / "missing.md")},
        {"session_id": "session-2", "status": "running", "notices": [{"body": long_body}]},
    ]
    journal = tmp_path / run_name if with_run else None

    wait_output.print_rows(rows, journal=journal)

    captured = capsys.readouterr()
    terminal_line = f"終了行: session_id=session-1 label=なし status=completed agent_message_path={tmp_path / 'missing.md'}"
    assert terminal_line in captured.out.splitlines()
    assert "次の操作:" in captured.err
    if with_run:
        assert f"{wait_summary.NOTICE_RECORD_PREFIX}{journal}" in captured.out.splitlines()
        assert long_body not in captured.out
        assert len(captured.out.encode("utf-8")) <= wait_summary.BODY_BUDGET_BYTES
    else:
        assert long_body in captured.out


def test_wait_summary_keeps_earlier_bodies_and_skips_oversized_or_unreadable(tmp_path: pathlib.Path) -> None:
    long_body = tmp_path / "long.md"
    long_body.write_text("長" * wait_summary.BODY_BUDGET_BYTES, encoding="utf-8")
    short_body = tmp_path / "short.md"
    short_body.write_text("短い本文\n", encoding="utf-8")
    missing_body = tmp_path / "missing.md"
    rows: list[dict[str, Any]] = [
        {"session_id": "session-0", "status": "running", "notices": [{"body": "通知本文"}]},
        {"session_id": "session-1", "status": "completed", "agent_message_path": str(long_body)},
        {"session_id": "session-2", "status": "failed", "label": "検証", "agent_message_path": str(short_body)},
        {"session_id": "session-3", "status": "completed", "agent_message_path": str(missing_body)},
    ]

    assert wait_summary.render(rows).splitlines() == [
        "終了した担当: 3件 session-1=completed、session-2(検証)=failed、session-3=completed",
        "通知: 1件（session_id: session-0）",
        "本文開始: session_id=session-0",
        "通知本文",
        "本文終了: session_id=session-0",
        "終了: 3件",
        f"終了行: session_id=session-1 label=なし status=completed agent_message_path={long_body}",
        f"終了行: session_id=session-2 label=検証 status=failed agent_message_path={short_body}",
        "本文開始: session_id=session-2",
        "短い本文",
        "本文終了: session_id=session-2",
        f"終了行: session_id=session-3 label=なし status=completed agent_message_path={missing_body}",
    ]
    assert wait_summary.terminal_session_ids(wait_summary.render(rows)) == {"session-1", "session-2", "session-3"}


def test_wait_summary_shows_error_and_next_action_for_failed_row(tmp_path: pathlib.Path) -> None:
    """失敗で終了した行の要約は`error`と`next_action`を示し、委譲元が原因と次の操作を読める。

    `error`と`next_action`が要約に無いと、本文が空か作業途中の文である失敗を、委譲元が原因不明として継続を送る。
    """
    body_path = tmp_path / "body.md"
    body_path.write_text("", encoding="utf-8")
    next_action = "利用上限による失敗なら別のmodel_typeでstartし直す（例: model_type=review）"
    row: dict[str, Any] = {
        "session_id": "session-1",
        "label": "WI投入",
        "status": "failed",
        "agent_message": "",
        "engine": "codex",
        "model": "gpt-5.6-sol",
        "effort": "medium",
        "model_type": "execute",
        "error": {
            "codexErrorInfo": "usageLimitExceeded",
            "message": "Your workspace is out of credits. Add credits to continue.",
        },
        "next_action": next_action,
        "agent_message_path": str(body_path),
    }

    lines = wait_summary.render([row]).splitlines()
    assert lines[0] == f"次の操作: session_id=session-1 {next_action}"
    terminal_line = next(line for line in lines if line.startswith("終了行: "))
    assert terminal_line == (
        f"終了行: session_id=session-1 label=WI投入 status=failed agent_message_path={body_path}"
        " engine=codex model=gpt-5.6-sol effort=medium model_type=execute"
        ' error={"codexErrorInfo":"usageLimitExceeded","message":"Your workspace is out of credits. Add credits to continue."}'
        f' next_action="{next_action}"'
    )


@pytest.mark.usefixtures("session_environment")
def test_wait_frontloads_recovery_without_changing_saved_and_terminal_results(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    body = tmp_path / "body.md"
    body.write_text("長い本文" * wait_summary.BODY_BUDGET_BYTES, encoding="utf-8")
    rows: list[dict[str, Any]] = [
        {
            "session_id": session_id,
            "status": status,
            "label": "長いラベル" * 50,
            "agent_message_path": str(body),
            "next_action": action,
        }
        for session_id, status, action in (
            ("session-1", "interrupted", 'start(handoff_from="session-1")'),
            ("session-2", "failed", 'start(handoff_from="session-2")'),
            ("session-3", "completed", "レビュー結果を受領しました"),
        )
    ]
    rows[-1]["read_requirements"] = ["reviewee.md"]
    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: True)
    wait_output.print_rows(rows, journal=None)
    text = capsys.readouterr().out
    lines = text.splitlines()
    assert lines[:2] == [f"次の操作: session_id={row['session_id']} {row['next_action']}" for row in rows[:2]]
    terminal = [line for line in lines if line.startswith("終了行: ")]
    assert all(row["next_action"] not in line[:200] for row, line in zip(rows, terminal, strict=True))
    assert "レビュー結果を受領しました" in terminal[-1]
    assert 'read_requirements=["reviewee.md"]' in terminal[-1]
    assert "長い本文" not in text
    assert wait_summary.terminal_session_ids(text) == {row["session_id"] for row in rows}

    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
    wait_output.print_rows(rows, journal=None)
    human = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["next_action"] for row in human] == [row["next_action"] for row in rows]


def test_wait_summary_shows_all_fields_except_body_and_notices() -> None:
    row: dict[str, Any] = {
        "new_field": "追加の値",
        "agent_message": "本文",
        "notices": [{"body": "通知本文"}],
        "status": "completed",
        "agent_message_path": "/nonexistent/body.md",
        "spaced": "a b",
        "empty": "",
        "count": 3,
        "session_id": "session-1",
        "label": "調査",
    }

    terminal_line = next(line for line in wait_summary.render([row]).splitlines() if line.startswith("終了行: "))
    assert terminal_line == (
        "終了行: session_id=session-1 label=調査 status=completed agent_message_path=/nonexistent/body.md"
        ' new_field=追加の値 spaced="a b" empty="" count=3'
    )
    assert "本文" not in terminal_line
    assert "通知本文" not in terminal_line


def test_agents_list_keeps_long_usage_limit_waits_read_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """古い活動記録の待機rootと利用上限待機中の委譲先を表示し、保存状態を維持する。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    identity = session_registry.ProcessIdentity.of(os.getpid())
    assert identity is not None
    with monkeypatch.context() as activity_clock:
        activity_clock.setattr(session_activity.time, "time", lambda: 1.0)
        for event in ("SessionStart", "Stop"):
            session_activity.record_activity(
                {"session_id": "root-waiting", "hook_event_name": event},
                process=session_activity.HostProcess("claude", identity),
                state_root=tmp_path,
            )
    _write_root_sessions(
        tmp_path,
        "root-with-child",
        [
            {
                "session_id": "waiting-child",
                "status": "running",
                "progress": "進捗",
                "started_at": "2026-09-01T00:00:00+00:00",
                "updated_at": "2026-09-01T00:00:00+00:00",
                "api_error": {
                    "type": "usage_limit",
                    "limit_type": "five_hour",
                    "first_at": "2026-09-01T00:00:00+00:00",
                    "resets_at": "2099-01-01T00:00:00+00:00",
                },
            }
        ],
    )
    before = {
        path.relative_to(tmp_path): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    parser = argparse.ArgumentParser()
    commands.build_parser(parser)
    assert commands.dispatch(parser.parse_args(["list"]), environment={}) == 0
    output = capsys.readouterr().out
    assert "root root-waiting" in output
    assert "root root-with-child" in output
    assert "waiting-child" in output
    assert "利用上限の解除待ち five_hour" in output
    after = {
        path.relative_to(tmp_path): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    assert after == before


@pytest.mark.usefixtures("session_environment")
def test_wait_frontloads_finished_and_handoff_sessions_among_many_long_results(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """17件の終了と長い本文でも、先頭で終了・後任起動が必要・起動済みの担当を区別できる。  pyfltr: allow-comment

    2026-11-29、22KBの待機出力の冒頭だけを読んだ統括が、11本のレーンの失敗に約10分気付かなかった。
    """
    body = tmp_path / "body.md"
    body.write_text("長い本文" * wait_summary.BODY_BUDGET_BYTES, encoding="utf-8")
    rows: list[dict[str, Any]] = []
    for index in range(17):
        session_id = f"lane-{index:02d}-id"
        row: dict[str, Any] = {
            "session_id": session_id,
            "label": f"lane-{index:02d}-exec " + "長いラベル" * 30,
            "status": "completed",
            "agent_message_path": str(body),
            "error": {"detail": "長い属性" * 200},
        }
        if index < 4:
            row["status"] = "failed"
            row["next_action"] = f'`start`へ`{{"handoff_from": "{session_id}"}}`を渡して引き継ぐ。'
        elif index < 6:
            row["next_action"] = f"前任 {session_id} は後任 succ-{index} へ引き継ぎ済み。同じ前任から後任を起動し直さず確かめる"
        rows.append(row)
    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: True)

    wait_output.print_rows(rows, journal=None)

    lines = capsys.readouterr().out.splitlines()
    actions = [line for line in lines if line.startswith("次の操作: ")]
    assert lines[: len(actions)] == actions and len(actions) == 4
    overview, required, started = lines[4:7]
    assert overview.startswith("終了した担当: 17件 ")
    assert all(f"{row['session_id']}(lane-" in overview for row in rows)
    assert overview.count("=failed") == 4 and overview.count("=completed") == 13
    assert required.startswith("後任起動が必要な担当: 4件 ")
    assert all(f"lane-{index:02d}-id(" in required for index in range(4))
    assert "handoff_from" not in required
    assert started.startswith("後任起動済みの担当: 2件 ")
    assert "lane-04-id(" in started and "→succ-4" in started and "→succ-5" in started
    assert len("\n".join(lines[:7]).encode("utf-8")) < 8000
    assert "長い本文" not in "\n".join(lines[:7]) and "長い属性" not in "\n".join(lines[:7])

    monkeypatch.setattr(wait_output, "is_agent_environment", lambda: False)
    wait_output.print_rows(rows, journal=None)
    machine = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(row["session_id"], row["status"], row.get("next_action")) for row in machine] == [
        (row["session_id"], row["status"], row.get("next_action")) for row in rows
    ]
