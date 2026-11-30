import datetime
import pathlib

import append_progress_log
import pytest


def _plan(heading: str = "進捗ログ", *, newline: str = "\n", final_newline: bool = True) -> str:
    content = newline.join(
        [
            "# 計画",
            "",
            f"## {heading}",
            "",
            "| 日時 | 完了した工程 | 結果・特記事項 |",
            "| --- | --- | --- |",
        ]
    )
    return content + (newline if final_newline else "")


@pytest.mark.parametrize("heading", ["進捗ログ", "進捗ログ（実行時）"])
def test_appends_local_clock_row_for_current_and_legacy_heading(tmp_path: pathlib.Path, heading: str) -> None:
    path = tmp_path / "plan.md"
    path.write_text(_plan(heading), encoding="utf-8")
    now = datetime.datetime(2026, 9, 20, 12, 34, tzinfo=datetime.timezone(datetime.timedelta(hours=9)))

    append_progress_log.append_progress_log(path, "工程", "成功", clock=lambda: now)

    assert path.read_text(encoding="utf-8").endswith("| 2026-09-20T12:34:00+09:00 | 工程 | 成功 |\n")


def test_keeps_minute_format_when_plan_already_has_minute_rows(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "plan.md"
    path.write_text(_plan() + "| 2026-09-20 12:00 | 開始: 実装 | |\n", encoding="utf-8")
    now = datetime.datetime(2026, 9, 20, 12, 34, 56, tzinfo=datetime.timezone(datetime.timedelta(hours=9)))

    append_progress_log.append_progress_log(path, "終了: 実装", "成功", clock=lambda: now)

    assert path.read_text(encoding="utf-8").endswith("| 2026-09-20 12:34 | 終了: 実装 | 成功 |\n")


def test_preserves_crlf_and_missing_final_newline(tmp_path: pathlib.Path) -> None:
    """既存のCRLFを維持し、末尾改行が無い表にも1行を追加する。"""
    path = tmp_path / "plan.md"
    path.write_bytes(_plan(newline="\r\n", final_newline=False).encode())
    now = datetime.datetime(2026, 9, 20, 3, 34, tzinfo=datetime.UTC)

    append_progress_log.append_progress_log(path, "工程", "成功", clock=lambda: now)

    updated = path.read_bytes()
    assert b"\r\n" in updated
    assert not updated.endswith(b"\n")
    assert updated.endswith("| 2026-09-20T03:34:00+00:00 | 工程 | 成功 |".encode())


def test_escapes_table_cells(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "plan.md"
    path.write_text(_plan(), encoding="utf-8")
    now = datetime.datetime(2026, 9, 20, 3, 34, tzinfo=datetime.UTC)

    append_progress_log.append_progress_log(path, "工程|A\nB", r"結果\値|C", clock=lambda: now)

    assert r"工程\|A<br>B | 結果\\値\|C" in path.read_text(encoding="utf-8")


def test_ignores_progress_heading_inside_code_fence(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "plan.md"
    path.write_text("# 計画\n\n````markdown\n## 進捗ログ\n````\n\n" + _plan().removeprefix("# 計画\n\n"), encoding="utf-8")
    now = datetime.datetime(2026, 9, 20, 3, 34, tzinfo=datetime.UTC)

    append_progress_log.append_progress_log(path, "工程", "成功", clock=lambda: now)

    assert path.read_text(encoding="utf-8").endswith("| 2026-09-20T03:34:00+00:00 | 工程 | 成功 |\n")


@pytest.mark.parametrize(
    "content",
    [
        "# 計画\n",
        _plan() + _plan(),
        "# 計画\n\n## 進捗ログ\n\n本文だけ。\n",
        "# 計画\n\n## 進捗ログ\n\n| 日時 | 工程 | 結果 |\n| --- | --- | --- |\n",
    ],
)
def test_rejects_invalid_structure_without_changes(tmp_path: pathlib.Path, content: str) -> None:
    path = tmp_path / "plan.md"
    original = content.encode()
    path.write_bytes(original)

    with pytest.raises(append_progress_log.ProgressLogError) as raised:
        append_progress_log.append_progress_log(path, "工程", "結果")

    assert path.read_bytes() == original

    next_action = raised.value.next_action
    assert (
        "`atk run-script wi-processing-list-check --" in next_action
        or "の列）だけの固定表を置いてから再実行する" in next_action
    )


def test_cli_structure_error_reports_next_action(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "plan.md"
    path.write_text("# 計画\n", encoding="utf-8")

    assert append_progress_log.main([str(path), "--completed-step", "工程", "--result", "結果"]) == 1

    lines = capsys.readouterr().err.splitlines()
    assert lines[0].startswith("進捗ログを更新できません: ")
    assert lines[1].startswith("次の操作: `atk run-script wi-processing-list-check --")


def test_rejects_non_utf8_without_changes(tmp_path: pathlib.Path) -> None:
    """UTF-8でない入力は変更しない。"""
    path = tmp_path / "plan.md"
    original = b"\x81"
    path.write_bytes(original)

    with pytest.raises(append_progress_log.ProgressLogError, match="UTF-8"):
        append_progress_log.append_progress_log(path, "工程", "結果")

    assert path.read_bytes() == original


def test_writer_failure_keeps_original_file(tmp_path: pathlib.Path) -> None:
    """原子的書込みが失敗した場合は元ファイルを保つ。"""
    path = tmp_path / "plan.md"
    original = _plan().encode()
    path.write_bytes(original)

    def fail_writer(_path: pathlib.Path, _content: str) -> None:
        raise OSError("write failed")

    with pytest.raises(OSError, match="write failed"):
        append_progress_log.append_progress_log(path, "工程", "結果", writer=fail_writer)

    assert path.read_bytes() == original


def test_cli_rejects_removed_start_head_option(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "plan.md"
    path.write_text(_plan(), encoding="utf-8")
    saved = path.read_bytes()
    with pytest.raises(SystemExit) as error_exit:
        append_progress_log.main([str(path), "--completed-step", "開始", "--result", "専用worktree", "--start-head", "HEAD"])
    assert error_exit.value.code == 2
    assert path.read_bytes() == saved


def test_main_rejects_saved_plan_root(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """保存済み計画の領域の計画は変更せずに失敗し、取得と保存の手順を示す。"""
    private_notes = tmp_path / "private-notes"
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(private_notes))
    path = private_notes / "plans" / "2026" / "09" / "28-example-1a2b.md"
    path.parent.mkdir(parents=True)
    path.write_text(_plan(), encoding="utf-8")
    original = path.read_bytes()

    assert append_progress_log.main([str(path), "--completed-step", "工程", "--result", "結果"]) == 1

    error = capsys.readouterr().err
    assert "\n次の操作: " in error
    assert "`atk wi-processing-lists checkout <保存元の絶対パス>`" in error
    assert "`atk wi-processing-lists commit <取得先の絶対パス>`" in error
    assert str(path) in error
    assert path.read_bytes() == original


def _related_plan(*wis: str) -> str:
    related = "".join(f"  - {wi}: 対応\n" for wi in wis)
    return "# 計画\n\n## 概要\n\n### 計画メタ情報\n\n- 関連WI:\n" + related + "\n" + _plan().removeprefix("# 計画\n\n")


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


@pytest.mark.parametrize("option", ["--datetime", "--time", "--recorded-at", "--now"])
def test_public_cli_rejects_time_arguments(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], option: str) -> None:
    path = tmp_path / "handoff.md"
    path.write_text("# 引き継ぎ\n", encoding="utf-8")
    argv = [str(path), "--handoff", "--completed-step", "検証", "--result", "成功", option, "2026-11-24T00:00:00Z"]
    with pytest.raises(SystemExit) as raised:
        append_progress_log.main(argv)
    assert raised.value.code == 2
    assert option in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == "# 引き継ぎ\n"


def _awi_plan(target_repo: pathlib.Path, *wis: str) -> str:
    related = "".join(f"  - {wi}\n" for wi in wis)
    return (
        f"---\nlaunch_route: process-wi lane-01\ntarget_repo: {target_repo}\n"
        f"related_wis:\n{related}work_kind: 通常変更\n---\n\n"
        "# 計画\n\n本文\n"
    )
