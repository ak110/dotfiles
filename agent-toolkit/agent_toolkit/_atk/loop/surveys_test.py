from __future__ import annotations

import argparse
import datetime
import json
import pathlib

import pytest

from agent_toolkit._atk.loop import cli, surveys
from agent_toolkit._common import agents_db, display_time


def _insert_survey(
    state_root: pathlib.Path,
    *,
    agent_id: str,
    created_at: float,
    ended_at: float,
    label: str,
    cwd: str,
    message: str,
    task_role: str | None = "improvement-survey.subagent.md",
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


def test_surveys_collect_role_document_zero_finding_and_legacy_records_excluding_other_roles(tmp_path: pathlib.Path) -> None:
    jst = datetime.timezone(datetime.timedelta(hours=9))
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
        task_role="improvement-survey.subagent.md",
    )
    _insert_survey(
        tmp_path,
        agent_id="a2-00000004-0000-4000-8000-000000000004",
        created_at=jan01,
        ended_at=jan01 + 60,
        label="plain-worker",
        cwd="/home/aki/pyfltr",
        message="完了: 手掛かりのない本文でも役割で対象になる",
        task_role="improvement-survey.subagent.md",
    )
    _insert_survey(
        tmp_path,
        agent_id="a2-00000005-0000-4000-8000-000000000005",
        created_at=jan02,
        ended_at=jan02 + 90,
        label="add-wi-survey-checkout",
        cwd="/home/aki/dotfiles",
        message="読んだ範囲と基点: 別役割の本文",
        task_role="add-wi.subagent.md",
    )

    summary = surveys.format_summary(state_root=tmp_path)
    lines = summary.splitlines()
    assert len(lines) == 3
    assert "webui | dotfiles |" in lines[1] and "| 0件 | なし | 2回" in lines[1]
    assert "plain-worker | pyfltr |" in lines[2]
    assert "old" not in summary and "add-wi-survey-checkout" not in summary

    detail = surveys.format_details("webui", state_root=tmp_path)
    assert "bbb2222" in detail and "aaa1111" in detail and "settings画面" in detail
    assert "plain-worker" not in detail


def test_surveys_show_and_query_prioritize_topic_match_over_newer_body_matches(tmp_path: pathlib.Path) -> None:
    jst = datetime.timezone(datetime.timedelta(hours=9))
    base = datetime.datetime(2027, 1, 1, 10, 0, tzinfo=jst).timestamp()
    _insert_survey(
        tmp_path,
        agent_id="a2-00000010-0000-4000-8000-000000000010",
        created_at=base,
        ended_at=base + 60,
        label="survey-ci-1000",
        cwd="/home/aki/dotfiles",
        message="起票・追記したWI: 0件\n読んだ範囲と基点: origin/develop ci-base-1\n読み残し: なし\n記録: /tmp/ci.md",
    )
    for index in range(6):
        at = base + (index + 1) * 3600
        _insert_survey(
            tmp_path,
            agent_id=f"a2-0000002{index}-0000-4000-8000-00000000002{index}",
            created_at=at,
            ended_at=at + 60,
            label=f"survey-other{index}-1200",
            cwd="/home/aki/dotfiles",
            message=f"起票・追記したWI: 0件\n読んだ範囲と基点: circe の記録 {index}\n読み残し: なし\n記録: /tmp/other{index}.md",
        )

    detail = surveys.format_details("ci", limit=5, state_root=tmp_path)
    assert detail.splitlines()[0].startswith("## ci（dotfiles / survey-ci-1000")
    assert "ci-base-1" in detail

    summary = surveys.format_summary(query="ci", limit=2, state_root=tmp_path)
    assert summary.splitlines()[1].startswith("ci | dotfiles |")


def test_surveys_cli_outputs_summary_and_details(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    jst = datetime.timezone(datetime.timedelta(hours=9))
    now = datetime.datetime(2027, 1, 2, 12, 0, tzinfo=jst).timestamp()
    _insert_survey(
        tmp_path,
        agent_id="a2-00000006-0000-4000-8000-000000000006",
        created_at=now - 120,
        ended_at=now - 60,
        label="survey-hooks-1158",
        cwd="/home/aki/dotfiles",
        message="起票・追記したWI: 0件\n読んだ範囲と基点: origin/develop ddd4444\n読み残し: なし\n記録: /tmp/hooks.md",
    )
    db_path = agents_db.database_path(tmp_path)
    monkeypatch.setattr(surveys.agents_db_storage, "database_path", lambda _root=None: db_path)

    parser = argparse.ArgumentParser(exit_on_error=False)
    cli.build_surveys_parser(parser)
    assert cli.cmd_surveys(parser.parse_args([])) == 0
    assert "hooks | dotfiles |" in capsys.readouterr().out
    assert cli.cmd_surveys(parser.parse_args(["--show", "hooks"])) == 0
    out = capsys.readouterr().out
    assert "ddd4444" in out and "/tmp/hooks.md" in out


def test_numbered_surveys_share_the_latest_result_before_partial_matches(tmp_path: pathlib.Path) -> None:
    labels = ["survey-ci"] * 5 + ["survey-ci-1000", "survey2-ci", "survey-ci10", "survey-ci11", "survey-sisterci10"]
    for index, label in enumerate(labels):
        _insert_survey(
            tmp_path,
            agent_id=f"session-{index}",
            created_at=1800000000 + index,
            ended_at=1800000060 + index,
            label=label,
            cwd="/repo",
            message=f"読んだ範囲と基点: commit-{index}\n読み残し: 次の範囲{index}",
        )

    detail = surveys.format_details("ci", state_root=tmp_path)
    assert detail.splitlines()[0].startswith("## ci（repo / survey-ci11 /")
    assert "commit-8\n読み残し: 次の範囲8" in detail
    for query in (None, "ci"):
        rows = surveys.format_summary(query=query, state_root=tmp_path).splitlines()[1:]
        assert len(rows) == 2
        if query:
            assert rows[0].startswith("ci | repo |")
        assert any(row.startswith("ci | repo |") and "| 9回 |" in row for row in rows)


@pytest.mark.parametrize(
    ("results", "elapsed", "misses", "waits"),
    [
        (["0件", "x.md 題"], 60, 0, False),
        (["x.md 題", "0件", "0件"], 60, 2, True),
        (["0件"], 2 * 3600, 1, False),
    ],
)
def test_a_topic_without_findings_is_offered_again_after_two_hours(
    tmp_path: pathlib.Path, results: list[str], elapsed: int, misses: int, waits: bool
) -> None:
    ended = datetime.datetime(2027, 1, 2, 12, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=9))).timestamp()
    for index, created in enumerate(results):
        _insert_survey(
            tmp_path,
            agent_id=f"session-{index}",
            created_at=ended - 60,
            ended_at=ended - (len(results) - 1 - index) * 60,
            label=f"survey-ci-{index}",
            cwd="/repo",
            message=f"起票・追記したWI: {created}\n読み残し: あり" + ("\n最初の回だけの語" if index == 0 else ""),
        )
    summary = surveys.format_summary(state_root=tmp_path, now=ended + elapsed)
    following = f"{display_time.format_display_time(ended + 2 * 3600)}以降" if waits else "可"
    assert summary.splitlines()[1].endswith(f"| {misses}回 | {following}")
    assert surveys.format_summary(query="最初の回だけの語", state_root=tmp_path, now=ended + elapsed) == summary
