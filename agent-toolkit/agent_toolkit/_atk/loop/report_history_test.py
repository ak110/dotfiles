import argparse
import json
import pathlib

import pytest

from agent_toolkit._atk.loop import cli, report_history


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


def test_invalid_history_is_not_overwritten(tmp_path: pathlib.Path) -> None:
    (tmp_path / "state.json").write_text('{"orchestrator":"current"}', encoding="utf-8")
    path = tmp_path / report_history.NAME
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="履歴"):
        report_history.record(tmp_path, "current", 1, "報告")
    assert json.loads(path.read_text(encoding="utf-8")) == {}
    path.write_text("[]", encoding="utf-8")
    report_history.record(tmp_path, "current", 2, "次の点検")
    assert report_history.read(tmp_path)[0]["text"] == "次の点検"
