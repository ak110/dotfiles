import datetime
import pathlib

import append_progress_log
import pytest


def test_main_rejects_saved_plan_root(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    private_notes = tmp_path / "private-notes"
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(private_notes))
    path = private_notes / "plans" / "2026" / "09" / "28-example-1a2b.md"
    path.parent.mkdir(parents=True)
    path.write_text("# 計画\n", encoding="utf-8")
    original = path.read_bytes()

    assert append_progress_log.main([str(path), "--handoff", "--completed-step", "工程", "--result", "結果"]) == 1

    error = capsys.readouterr().err
    assert "\n次の操作: " in error
    assert "`atk wi-processing-lists checkout <保存元の絶対パス>`" in error
    assert str(path) in error
    assert path.read_bytes() == original


def test_main_without_handoff_does_not_write(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "plan.md"
    path.write_text("---\nrelated_wis: []\n---\n# 計画\n", encoding="utf-8")
    original = path.read_bytes()

    assert append_progress_log.main([str(path), "--completed-step", "工程", "--result", "結果"]) == 2
    assert path.read_bytes() == original


def test_public_cli_handoff_progress_uses_current_utc_clock(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "handoff.md"
    quoted = "CI success（事象時刻: 2026-11-23T09:28:20Z、出所: gh run view）"
    for step, result in [("検証", "成功"), ("CI", quoted)]:
        before = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
        assert append_progress_log.main([str(path), "--handoff", "--completed-step", step, "--result", result]) == 0
        after = datetime.datetime.now(datetime.UTC)
        stamp, _, rest = path.read_text(encoding="utf-8").splitlines()[-1].partition(" ")
        recorded = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC)
        assert before <= recorded <= after
        assert rest == f"{step}: {result}"
    assert path.read_text(encoding="utf-8").splitlines()[0].endswith(" 検証: 成功")
