from __future__ import annotations

import argparse
import datetime
import json
import pathlib

import pytest

from agent_toolkit._atk.loop import cli, surveys
from agent_toolkit._common import agents_db


def _insert_survey(
    state_root: pathlib.Path,
    *,
    agent_id: str,
    created_at: float,
    ended_at: float,
    label: str,
    cwd: str,
    message: str,
    task_role: str | None = "improvement-survey",
) -> None:
    created_iso = datetime.datetime.fromtimestamp(created_at, datetime.timezone(datetime.timedelta(hours=9))).isoformat()
    ended_iso = datetime.datetime.fromtimestamp(ended_at, datetime.timezone(datetime.timedelta(hours=9))).isoformat()
    row: dict[str, object] = {
        "session_id": agent_id,
        "label": label,
        "cwd": cwd,
        "created_at": created_iso,
        "updated_at": ended_iso,
        "status": "completed",
        "turn_seq": 1,
    }
    if task_role is not None:
        row["task_role"] = task_role
    with agents_db.connect(state_root) as connection:
        connection.execute(
            "INSERT INTO agents(id, state, launcher, parent_id, conv_id, owner_root, owner_writer, cwd, caller, plugin_root, created_at, updated_at, row) "
            "VALUES (?, 'done', 'orch', NULL, NULL, 'orch', 'orch', ?, 'orch', '/plugin', ?, ?, ?)",
            (agent_id, cwd, created_iso, ended_iso, json.dumps(row, ensure_ascii=False)),
        )
        connection.execute(
            "INSERT INTO messages(agent_id, kind, turn_seq, created_at, consumed_at, body, response) "
            "VALUES (?, 'result', 1, ?, ?, ?, NULL)",
            (agent_id, ended_iso, ended_iso, json.dumps({"agent_message": message}, ensure_ascii=False)),
        )


def test_surveys_collect_zero_finding_and_legacy_records_from_agents_db(tmp_path: pathlib.Path) -> None:
    jst = datetime.timezone(datetime.timedelta(hours=9))
    now = datetime.datetime(2027, 1, 2, 12, 0, tzinfo=jst).timestamp()
    dec25 = datetime.datetime(2026, 12, 25, 23, 0, tzinfo=jst).timestamp()
    dec27 = datetime.datetime(2026, 12, 27, 10, 0, tzinfo=jst).timestamp()
    jan01 = datetime.datetime(2027, 1, 1, 15, 0, tzinfo=jst).timestamp()
    jan02 = datetime.datetime(2027, 1, 2, 9, 0, tzinfo=jst).timestamp()

    _insert_survey(
        tmp_path,
        agent_id="a2-00000001-0000-4000-8000-000000000001",
        created_at=dec25,
        ended_at=dec25 + 60,
        label="survey-old-2300",
        cwd="/home/aki/dotfiles",
        message="読んだ範囲と基点: 旧記録\n読み残し: なし",
        task_role=None,
    )
    _insert_survey(
        tmp_path,
        agent_id="a2-00000002-0000-4000-8000-000000000002",
        created_at=dec27,
        ended_at=dec27 + 60,
        label="survey-webui-1000",
        cwd="/home/aki/dotfiles",
        message="起票・追記したWI: 0件\n読んだ範囲と基点: origin/develop aaa1111 のserve画面\n読み残し: settings画面\n記録: /tmp/old.md",
        task_role=None,
    )
    _insert_survey(
        tmp_path,
        agent_id="a2-00000003-0000-4000-8000-000000000003",
        created_at=jan02,
        ended_at=jan02 + 60,
        label="survey-webui-0900",
        cwd="/home/aki/dotfiles",
        message="起票・追記したWI: 0件\n読んだ範囲と基点: origin/develop bbb2222 のsettings画面\n読み残し: なし\n記録: /tmp/new.md",
        task_role="improvement-survey",
    )
    _insert_survey(
        tmp_path,
        agent_id="a2-00000004-0000-4000-8000-000000000004",
        created_at=jan01,
        ended_at=jan01 + 60,
        label="survey-ci-1500",
        cwd="/home/aki/pyfltr",
        message="起票・追記したWI: 20270101-150000-001.md CI高速化\n読んだ範囲と基点: origin/main ccc3333\n読み残し: Windowsジョブ\n記録: /tmp/ci.md",
        task_role="improvement-survey",
    )

    summary = surveys.format_summary(days=30, now=now, state_root=tmp_path)
    lines = summary.splitlines()
    assert len(lines) == 3
    assert "webui | dotfiles |" in lines[1] and "| 0件 | なし | 2回" in lines[1]
    assert "ci | pyfltr |" in lines[2] and "| あり | あり | 1回" in lines[2]
    assert "old" not in summary

    detail = surveys.format_details("webui", days=30, now=now, state_root=tmp_path)
    assert "bbb2222" in detail and "aaa1111" in detail and "settings画面" in detail
    assert "ccc3333" not in detail


def test_surveys_cli_outputs_summary_and_details(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    jst = datetime.timezone(datetime.timedelta(hours=9))
    now = datetime.datetime(2027, 1, 2, 12, 0, tzinfo=jst).timestamp()
    _insert_survey(
        tmp_path,
        agent_id="a2-00000005-0000-4000-8000-000000000005",
        created_at=now - 120,
        ended_at=now - 60,
        label="survey-hooks-1158",
        cwd="/home/aki/dotfiles",
        message="起票・追記したWI: 0件\n読んだ範囲と基点: origin/develop ddd4444\n読み残し: なし\n記録: /tmp/hooks.md",
    )
    db_path = agents_db.database_path(tmp_path)
    monkeypatch.setattr(surveys.agents_db_storage, "database_path", lambda _root=None: db_path)
    monkeypatch.setattr(surveys.time, "time", lambda: now)

    parser = argparse.ArgumentParser(exit_on_error=False)
    cli.build_surveys_parser(parser)
    assert cli.cmd_surveys(parser.parse_args([])) == 0
    assert "hooks | dotfiles |" in capsys.readouterr().out
    assert cli.cmd_surveys(parser.parse_args(["--show", "hooks"])) == 0
    out = capsys.readouterr().out
    assert "ddd4444" in out and "/tmp/hooks.md" in out
