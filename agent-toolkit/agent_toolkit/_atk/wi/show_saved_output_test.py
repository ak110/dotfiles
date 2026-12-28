import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.output_file import AUTO_SAVE_THRESHOLD_BYTES
from agent_toolkit._atk.wi import show
from agent_toolkit.atk_test import _setup_notes, _write_awi_file, _write_uwi_file


@pytest.mark.parametrize("selection", ["single", "multiple", "all"])
def test_wi_show_saved_output_reports_user_fields(
    selection: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    item = _write_awi_file(notes, "comment.md", body="# 表題\n\n" + "長い本文\n" * 4000 + "\n## ユーザーコメント\n\n是正要求")
    item.write_text(
        item.read_text(encoding="utf-8").replace("type: awi", "type: awi\nobservation:\n  old: value"), encoding="utf-8"
    )
    _write_awi_file(notes, "plain.md", body="# コメントなし\n\n本文")
    _write_awi_file(notes, "fenced.md", body="# 引用\n\n```text\n## ユーザーコメント\n### 引用.md [inbox]\n---\ntype: awi\n---")
    _write_uwi_file(notes, "answered.md", question="確認しますか？\n\n```text\n## 回答\n```", answer="はい")
    names = ["comment.md", "plain.md", "fenced.md", "answered.md"]
    selected = names[:1] if selection == "single" else names
    arguments = ["--all"] if selection == "all" else selected
    options = ["--target-repo=all", "--skip-pull"]

    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "show", *arguments, *options], home=tmp_path)
    direct = capsys.readouterr().out
    monkeypatch.setenv("CLAUDECODE", "1")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "show", *arguments, *options], home=tmp_path)
    captured = capsys.readouterr()
    assert not captured.err
    report = captured.out.splitlines()
    assert report[0].startswith("保存先: ")
    saved = pathlib.Path(report[0].removeprefix("保存先: "))
    assert saved.read_text(encoding="utf-8") == direct
    assert report[1] == f"行数: {len(direct.splitlines())}"
    assert report[2].startswith("注意: ")
    lines = direct.splitlines()
    expected = [f"記入欄: comment.md ## ユーザーコメント あり 開始行: {lines.index('## ユーザーコメント') + 1}"]
    if selection != "single":
        expected.append(f"記入欄: answered.md ## 回答 あり 開始行: {len(lines) - lines[::-1].index('## 回答')}")

        expected.append("記入欄なし: 2件")
    assert sorted(report[3:]) == sorted(expected)
    assert report[-1] == expected[-1]


@pytest.mark.parametrize("count", [80, 1000])
def test_wi_show_saved_output_bounds_user_field_delivery(
    count: int, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    names = [f"comment-{index:04}.md" for index in range(count)]
    for name in names:
        _write_awi_file(notes, name, body="# 表題\n\n## ユーザーコメント\n\nコメント")
    _write_awi_file(notes, "plain.md", body="# 表題\n\n本文")
    monkeypatch.setenv("CLAUDECODE", "1")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "show", *names, "plain.md", "--target-repo=all", "--skip-pull"], home=tmp_path)
    captured = capsys.readouterr()
    assert not captured.err
    assert len(captured.out.encode("utf-8")) <= AUTO_SAVE_THRESHOLD_BYTES
    report = captured.out.splitlines()
    field_lines = [line for line in report if line.startswith("記入欄: ")]
    without_field = "記入欄なし: 1件"
    assert without_field in report
    saved = pathlib.Path(report[0].removeprefix("保存先: "))
    if count == 80:
        indexed = field_lines
        assert not (saved.parent / "user-fields.txt").exists()
    else:
        assert f"記入欄あり: 全{count}件" in report
        index_prefix = "記入欄の索引: "
        index = pathlib.Path(next(line.removeprefix(index_prefix) for line in report if line.startswith(index_prefix)))
        assert index.parent == saved.parent
        *indexed, summary = index.read_text(encoding="utf-8").splitlines()
        assert summary == without_field
        assert len(field_lines) == 20 and field_lines == indexed[:20]
        assert report[-1].startswith("次の操作:")
    assert [line.split()[1] for line in indexed] == names
    body = saved.read_text(encoding="utf-8").splitlines()
    assert all(body[int(line.rsplit(maxsplit=1)[-1]) - 1] == "## ユーザーコメント" for line in indexed)


def test_index_save_failure_does_not_emit_unbounded_listing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "output.txt"
    path.write_text("本文", encoding="utf-8")

    def fail_save(*_args: object, **_kwargs: object) -> pathlib.Path:
        raise OSError("試験用の書き込み失敗")

    monkeypatch.setattr(show, "save_text", fail_save)
    with pytest.raises(SystemExit, match="1"):
        show.report_saved_user_fields(path, 0, ["記入欄: comment.md ## ユーザーコメント あり 開始行: 1"])
    captured = capsys.readouterr()
    assert not captured.out and "記入欄の索引を保存できなかった" in captured.err
    assert path.read_text(encoding="utf-8") == "本文"


@pytest.mark.parametrize("selection", ["multiple", "all"])
def test_wi_show_saved_output_counts_items_without_user_field(
    selection: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    plain = [f"plain-{index:03}.md" for index in range(57)]
    commented = [f"comment-{index:03}.md" for index in range(3)]
    for name in plain:
        _write_awi_file(notes, name, body="# 表題\n\n本文")
    for name in commented:
        _write_awi_file(notes, name, body="# 表題\n\n## ユーザーコメント\n\nコメント")
    monkeypatch.setenv("CLAUDECODE", "1")
    arguments = ["--all"] if selection == "all" else [*plain, *commented]
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "show", *arguments, "--target-repo=all", "--skip-pull"], home=tmp_path)
    report = capsys.readouterr().out.splitlines()
    assert report[0].startswith("保存先: ")
    assert report[1].startswith("行数: ")
    fields = report[2:]

    assert sorted(line.split()[1] for line in fields[:-1]) == commented
    assert all(" あり 開始行: " in line for line in fields[:-1])
    assert fields[-1] == f"記入欄なし: {len(plain)}件"
    assert not any(name in line for line in fields for name in plain)


def test_user_field_location_points_thread_user_post_not_heading() -> None:
    body = "\n".join(
        [
            "# 確認しますか？",
            "",
            '<!-- atk-uwi-post {"id":"a1","author":"agent","kind":"question","at":"2026-12-14T00:00:00+00:00",'
            '"question":"確認しますか？","choices":[{"label":"はい","description":""},{"label":"いいえ","description":""}],'
            '"reason":"[出所: なし] 試験","verification":"不要（試験）"} -->',
            "",
            "## 回答",
            "",
            '<!-- atk-uwi-post {"id":"u1","author":"user","kind":"answer","at":"2026-12-14T00:01:00+00:00"} -->',
            "",
            "## 回答",
            "はい",
            "",
            "<!-- atk-uwi-thread-end -->",
            "",
        ]
    )
    text = "---\ntype: uwi\nstate: inbox\n---\n\n" + body
    expected_line = text.splitlines().index(body.splitlines()[6]) + 1
    assert show.user_field_location(text, "uwi") == (show.THREAD_USER_FIELD, expected_line)
    unanswered = text.replace(body.splitlines()[6] + "\n\n## 回答\nはい\n", "")
    assert show.user_field_location(unanswered, "uwi") is None
