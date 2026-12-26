import argparse
import datetime
import pathlib
import time

import pytest

from agent_toolkit._atk.loop import cli, periodic, report_history, supervisor_records


def test_reports_survive_rotation_and_retries(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state.json"
    state.write_text('{"orchestrator":"first"}', encoding="utf-8")
    monkeypatch.setattr(cli.runner, "root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    parser = argparse.ArgumentParser()
    cli.build_judgment_parser(parser)
    body = tmp_path / "report.md"
    args = parser.parse_args(["report", "--file", str(body), "--checked-at", "2026-01-01T01:02:03+09:00"])
    for text in ("## 検証中", "## 公開を待っています"):
        body.write_text(text, encoding="utf-8")
        assert cli.cmd_judgment(args) == 0
    rows = report_history.read(tmp_path)
    assert len(rows) == 1 and rows[0]["text"] == "## 公開を待っています"
    state.write_text('{"orchestrator":"next"}', encoding="utf-8")
    at = rows[0]["at"]
    report_history.record(tmp_path, "next", at + 1, "公開済み")
    with pytest.raises(ValueError, match="現在のオーケストレーター"):
        cli.cmd_judgment(args)
    assert [row["session"] for row in report_history.read(tmp_path)] == ["next", "first"]
    for offset in range(2, 23):
        report_history.record(tmp_path, "next", at + offset, "変更なし")
    assert [row["at"] for row in report_history.read(tmp_path)] == list(range(at + 22, at + 2, -1))
    assert not (tmp_path / "judgment.json").exists()


@pytest.mark.parametrize("original", [b"{}", b"[", b"\xff"])
def test_invalid_history_is_not_overwritten(tmp_path: pathlib.Path, original: bytes) -> None:
    (tmp_path / "state.json").write_text('{"orchestrator":"current"}', encoding="utf-8")
    path = tmp_path / report_history.NAME
    path.write_bytes(original)
    with pytest.raises(ValueError, match="現在のオーケストレーター"):
        report_history.record(tmp_path, "previous", 1, "前任")
    assert path.read_bytes() == original
    report_history.record(tmp_path, "current", 1, "報告")
    report_history.record(tmp_path, "current", 2, "次の点検")
    assert [row["text"] for row in report_history.read(tmp_path)] == ["次の点検", "報告"]
    assert [item.read_bytes() for item in tmp_path.glob("report-history-*.invalid")] == [original]


@pytest.mark.parametrize("job", periodic.JOBS, ids=periodic.KEYS)
def test_broken_periodic_record_does_not_silence_a_job(tmp_path: pathlib.Path, job: periodic.Job) -> None:
    (tmp_path / "state.json").write_text('{"orchestrator":"current"}', encoding="utf-8")
    (tmp_path / periodic.FILE).write_text("{", encoding="utf-8")
    assert periodic.read_observed(tmp_path) is None
    now = job.interval + supervisor_records.DELIVERY_DEADLINE_SECONDS + 1
    assert job in [
        item.job
        for item in periodic.due_jobs(periodic.read(tmp_path), {}, 0, [], now, publishing=lambda: True)
        if item.standalone
    ]
    periodic.record(tmp_path, "current", [job.key], now)
    assert periodic.read_observed(tmp_path) == {job.key: now}
    assert job not in [
        item.job for item in periodic.due_jobs(periodic.read(tmp_path), {}, 0, [], now + 1, publishing=lambda: True)
    ]


def test_report_format_warnings_do_not_prevent_recording(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "state.json").write_text('{"orchestrator":"first"}', encoding="utf-8")
    monkeypatch.setattr(cli.runner, "root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    parser = argparse.ArgumentParser()
    cli.build_judgment_parser(parser)
    body = tmp_path / "report.md"
    args = parser.parse_args(["report", "--file", str(body), "--checked-at", "2026-01-01T01:02:03+09:00"])
    headings = ["## 次のリリース", "## 前回の報告から使えるようになったもの", "## 進行中の変更"]
    for titles, suffix, warning in (
        (headings, ".md", ""),
        (headings[:-1], ".md", "見出し"),
        (headings[::-1], ".md", "見出し"),
        (headings, "", "拡張子"),
        (headings, ".mdはlane-20261224-092319-502の担当へ", ""),
    ):
        text = "\nなし\n".join(titles) + f"\n20261212-192036-001{suffix} 画面"
        body.write_text(text, encoding="utf-8")
        assert cli.cmd_judgment(args) == 0
        error = capsys.readouterr().err
        assert warning in error if warning else not error
        assert report_history.read(tmp_path)[0]["text"] == text


def test_lane_rows_added_to_the_report_do_not_warn_about_wi_names(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "state.json").write_text('{"orchestrator":"first"}', encoding="utf-8")
    monkeypatch.setattr(cli.runner, "root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    monkeypatch.setattr(cli.snapshot, "scan_entries", lambda _: None)
    added = "20261224-092319-502は担当停止"
    monkeypatch.setattr(cli.lane_presence, "collect", lambda: ([], [added]))
    parser = argparse.ArgumentParser()
    cli.build_judgment_parser(parser)
    assert cli.cmd_judgment(parser.parse_args(["report", "--text", "## 進行中の変更\n20261212-192036-001.md 画面"])) == 0
    assert "拡張子" not in capsys.readouterr().err
    assert added in report_history.read(tmp_path)[0]["text"]


def test_report_keeps_the_release_snapshot(tmp_path, monkeypatch, capsys):
    (tmp_path / "state.json").write_text('{"orchestrator":"first"}')
    monkeypatch.setattr(cli.runner, "root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    releases = {"dotfiles": [{"filename": "20261212-192036-001.md", "title": "画面"}]}
    monkeypatch.setattr(cli.snapshot, "collect", lambda: pytest.fail("全体の集計を呼んだ"))
    monkeypatch.setattr(cli.snapshot, "scan_entries", lambda _: [])
    monkeypatch.setattr(cli.release_items, "collect", lambda _: releases)
    parser = argparse.ArgumentParser()
    cli.build_judgment_parser(parser)
    body = tmp_path / "report.md"
    body.write_text("## 次のリリース\nCI後の見込み\n## 前回の報告から使えるようになったもの\nなし\n## 進行中の変更\nなし")
    args = parser.parse_args(["report", "--file", str(body), "--checked-at", "2026-01-01T01:02:03+09:00"])
    assert cli.cmd_judgment(args) == 0
    assert not capsys.readouterr().err
    assert report_history.read(tmp_path)[0]["next_release"] == releases
    monkeypatch.setattr(cli.snapshot, "scan_entries", lambda _: None)
    assert cli.cmd_judgment(args) == 0
    assert report_history.read(tmp_path)[0]["next_release"] is None


def test_judgment_records_checked_time_and_lane_presence(tmp_path, monkeypatch):
    (tmp_path / "state.json").write_text('{"orchestrator":"first"}')
    monkeypatch.setattr(cli.runner, "root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    monkeypatch.setattr(cli.snapshot, "scan_entries", lambda _: None)
    monkeypatch.setattr(cli.lane_presence, "collect", lambda: (["lane-01"], ["lane-03は担当停止"]))
    parser = argparse.ArgumentParser()
    cli.build_judgment_parser(parser)
    text = "## 進行中の変更\n再発防止: 確認項目: dir-870 を後任に伝える"
    assert cli.cmd_judgment(parser.parse_args(["report", "--text", text, "--checked-at", "2026-01-01T01:02:03+09:00"])) == 0
    (row,) = report_history.read(tmp_path)
    assert "lane-03は担当停止" in row["text"] and row["text"].endswith("dir-870 を後任に伝える")
    assert row["at"] == int(datetime.datetime.fromisoformat("2026-01-01T01:02:03+09:00").timestamp())


def test_report_accepts_lane_names_and_defaults_to_the_current_time(tmp_path, monkeypatch):
    (tmp_path / "state.json").write_text('{"orchestrator":"first"}')
    monkeypatch.setattr(cli.runner, "root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    monkeypatch.setattr(cli.snapshot, "scan_entries", lambda _: None)
    monkeypatch.setattr(cli.lane_presence, "collect", lambda: (["lane-01"], []))
    parser = argparse.ArgumentParser()
    cli.build_judgment_parser(parser)
    body = tmp_path / "report.md"
    body.write_text("## 進行中の変更\nレーン3で画面を直している", encoding="utf-8")
    before = time.time()
    assert cli.cmd_judgment(parser.parse_args(["report", "--file", str(body)])) == 0
    (row,) = report_history.read(tmp_path)
    assert int(before) <= row["at"] <= time.time()
    assert row["text"] == "## 進行中の変更\n稼働を確認したレーン: lane-01\n\nレーン3で画面を直している"
    future = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)).isoformat()
    local = "2026-01-01T01:02:03"
    expected = {local: datetime.datetime.fromisoformat(local).astimezone().timestamp(), future: time.time()}
    for given, at in expected.items():
        assert cli.cmd_judgment(parser.parse_args(["report", "--file", str(body), "--checked-at", given])) == 0
        assert any(abs(row["at"] - at) < 60 for row in report_history.read(tmp_path)), given
