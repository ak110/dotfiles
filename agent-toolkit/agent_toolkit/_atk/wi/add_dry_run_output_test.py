import pathlib
import re
import subprocess
from types import ModuleType
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import outcome
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._atk.wi import add, add_cli, add_reports
from agent_toolkit._atk.wi.mutations import content
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_add_support import _patch_cmd_add_operations
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY, AGENT_AWI_SECTIONS
from agent_toolkit.atk_test import _make_subprocess_fake, _setup_notes, _write_awi_file

_SAVED_PREFIX = "出力保存先: "


def _split_saved(output: str) -> tuple[str, pathlib.Path]:
    body, _, last = output.rstrip("\n").rpartition("\n")
    assert last.startswith(_SAVED_PREFIX), output
    assert _SAVED_PREFIX not in body
    return body + "\n", pathlib.Path(last.removeprefix(_SAVED_PREFIX))


def _draft(title: str, deferral: str | None) -> str:
    intro = f"{deferral}\n\n" if deferral is not None else ""
    return f"# {title}\n\n{intro}{AGENT_AWI_SECTIONS}"


def _add_argv(tmp_path: pathlib.Path, drafts: list[str]) -> list[str]:
    argv = ["wi", "add", "--dry-run", "--source", "test", "--target-repo", "github.com/example/repo"]
    for index, text in enumerate(drafts):
        path = tmp_path / f"draft-{index}.md"
        path.write_text(text, encoding="utf-8")
        argv.extend(["--body-file", str(path)])
    return argv


def _run(argv: list[str], home: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> tuple[int | str | None, str, str]:
    with pytest.raises(SystemExit) as finished:
        atk.main(argv, home=home)
    output = capsys.readouterr()
    return finished.value.code, output.out, output.err


def test_add_multiple_drafts_saves_whole_stdout_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    drafts = [_draft("1件目", "対象は実装時に決める。"), _draft("2件目", "差があるかを実装時に調べる。")]

    code, out, err = _run(_add_argv(tmp_path, drafts), tmp_path, capsys)

    assert code == 0, err
    body, saved = _split_saved(out)
    assert saved.is_absolute()
    assert saved.read_bytes() == body.encode("utf-8")
    sources = [str((tmp_path / f"draft-{index}.md").resolve()) for index in range(2)]
    assert body.count("成功: 投入前の検証が成立した") == 1
    for source, line, phrase in zip(
        sources, ["対象は実装時に決める。", "差があるかを実装時に調べる。"], ["実装時…決め", "実装時…調べ"], strict=True
    ):
        assert f"原稿: {source}" in body
        assert f"（{source}）" in body
        assert f"情報: 先送りの候補 3行目（一致: {phrase}）: {line}" in body
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_add_dry_run_warns_for_each_unclassified_awi_without_saving(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    kinds = ("", "kind: defect", "kind: bug", "kind: feature")
    drafts = [f"---\n{kind}\n---\n\n{_draft(f'分類 {index}', None)}" for index, kind in enumerate(kinds)]

    code, out, err = _run(_add_argv(tmp_path, drafts), tmp_path, capsys)

    assert code == 0, err
    body, saved = _split_saved(out)
    warning_lines = [line for line in body.splitlines() if line.startswith("警告: AWIのkindが未指定か不正")]
    assert warning_lines == [
        f"警告: AWIのkindが未指定か不正。原稿を確認: {(tmp_path / f'draft-{index}.md').resolve()}" for index in (0, 1)
    ]
    assert body.count("次の操作: 起草時に要望はkind: feature、不具合はkind: bugを指定する") == 2
    assert "成功: 投入前の検証が成立した（--dry-runのため保存していない）" in body
    assert "警告: AWIのkind" not in err
    assert saved.read_bytes() == body.encode("utf-8")
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_add_without_candidates_still_saves(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)

    code, out, err = _run(_add_argv(tmp_path, [_draft("候補なし", None)]), tmp_path, capsys)

    assert code == 0, err
    body, saved = _split_saved(out)
    assert "先送りの候補" not in body
    assert saved.read_bytes() == body.encode("utf-8")


@pytest.mark.parametrize(
    ("operation", "count", "names"),
    [
        ("add", 1, ["draft-opening.md"]),
        ("add", 2, ["draft-opening-1.md", "draft-opening-2.md"]),
        ("edit", 1, ["draft-opening.md"]),
    ],
)
def test_dry_run_saves_openings_beside_output(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    count: int,
    names: list[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    argv = _add_argv(tmp_path, [_draft(f"{index + 1}件目", None) for index in range(count)])
    if operation == "edit":
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        path = _write_awi_file(notes, "draft.md", body=AGENT_AWI_BODY)
        argv = ["wi", "edit", path.name, "--dry-run", "--body-file", str(tmp_path / "draft-0.md")]

    code, out, err = _run(argv, tmp_path, capsys)

    assert code == 0, err
    _, saved = _split_saved(out)
    openings = [pathlib.Path(line) for line in re.findall(r"^冒頭保存先: (.+)$", out, re.MULTILINE)]
    assert openings == [saved.parent / name for name in names]
    for index, opening in enumerate(openings):
        assert opening.read_text(encoding="utf-8").startswith(f"# {index + 1}件目\n")


def test_edit_single_draft_saves_whole_stdout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    path = _write_awi_file(notes, "draft.md", body=AGENT_AWI_BODY)
    original = path.read_bytes()
    draft = tmp_path / "draft.md"
    draft.write_text(_draft("編集", "対象は実装時に決める。"), encoding="utf-8")

    code, out, err = _run(["wi", "edit", path.name, "--dry-run", "--body-file", str(draft)], tmp_path, capsys)

    assert code == 0, err
    body, saved = _split_saved(out)
    assert saved.read_bytes() == body.encode("utf-8")
    assert "情報: 先送りの候補 3行目（一致: 実装時…決め）: 対象は実装時に決める。" in body
    assert "警告:" not in err
    assert body.count("成功: 編集前の検証が成立した（--dry-runのため保存していない）: draft.md\n") == 1
    assert path.read_bytes() == original


@pytest.mark.parametrize("operation", ["add", "edit"])
def test_dry_run_saves_warning_at_its_position_without_moving_terminal_output(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    argv = _add_argv(tmp_path, [_draft("警告を保存", None)])
    target: ModuleType = add_cli
    if operation == "edit":
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        path = _write_awi_file(notes, "draft.md", body=AGENT_AWI_BODY)
        argv = ["wi", "edit", path.name, "--dry-run", "--body-file", str(tmp_path / "draft-0.md")]
        target = add

    def print_with_warning(*args: Any, **kwargs: Any) -> None:
        print("情報: 警告を発生させる前")
        outcome.report_warning("参照先を確認できない", next_action="参照先を取得する")
        add_reports.print_draft_openings(*args, **kwargs)

    monkeypatch.setattr(target, "print_draft_openings", print_with_warning)
    code, out, err = _run(argv, tmp_path, capsys)
    assert code == 0, err
    body, saved = _split_saved(out)
    warning = "警告: 参照先を確認できない\n次の操作: 参照先を取得する\n"
    assert err.count(warning) == 1
    assert warning not in out
    check = "投入前の検証" if operation == "add" else "編集前の検証"
    suffix = "" if operation == "add" else ": draft.md"
    result = (
        f"警告: dry-runで警告が1件出たため、{check}は成立していない（--dry-runのため保存していない）{suffix}\n"
        "次の操作: 上の警告の原因を除いてdry-runをやり直す\n"
    )
    assert err.count(result) == 1
    assert "成功:" not in out
    saved_text = saved.read_text(encoding="utf-8")
    assert saved_text.count(warning) == 1
    assert saved_text.count(result) == 1
    before, after = body.split("情報: 警告を発生させる前\n")
    assert saved_text.replace(result, "") == before + "情報: 警告を発生させる前\n" + warning + after


def test_append_dry_run_with_warning_reports_warning_instead_of_success(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    path = _write_awi_file(notes, "draft.md", body=AGENT_AWI_BODY)
    draft = tmp_path / "append.md"
    draft.write_text("## 追加\n\n- 追記する。\n", encoding="utf-8")
    original_append = content.append_entry_content

    def append_with_warning(*args: Any, **kwargs: Any) -> None:
        outcome.report_warning("宛先を照合できない", next_action="宛先を確かめる")
        original_append(*args, **kwargs)

    monkeypatch.setattr(content, "append_entry_content", append_with_warning)
    code, out, err = _run(["wi", "edit", path.name, "--append", "--dry-run", "--body-file", str(draft)], tmp_path, capsys)

    assert code == 0, err
    _, saved = _split_saved(out)
    result = (
        "警告: dry-runで警告が1件出たため、追記前の検証は成立していない（--dry-runのため保存していない）: draft.md\n"
        "次の操作: 上の警告の原因を除いてdry-runをやり直す\n"
    )
    assert err.count(result) == 1
    assert "成功:" not in out
    saved_text = saved.read_text(encoding="utf-8")
    assert saved_text.count("警告: 宛先を照合できない\n") == 1
    assert saved_text.count(result) == 1


@pytest.mark.parametrize("operation", ["add", "edit"])
def test_save_failure_exits_nonzero_without_result(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    argv = _add_argv(tmp_path, [_draft("保存失敗", "対象は実装時に決める。")])
    if operation == "edit":
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        path = _write_awi_file(notes, "draft.md", body=AGENT_AWI_BODY)
        argv = ["wi", "edit", path.name, "--dry-run", "--body-file", str(tmp_path / "draft-0.md")]

    def fail_prepare(*_args: object, **_kwargs: object) -> pathlib.Path:
        raise ManagedTempError("保存領域を準備できない")

    monkeypatch.setattr(add_reports, "create_output_temp", fail_prepare)
    code, out, err = _run([*argv, "--opening-output", str(tmp_path / "opening.md")], tmp_path, capsys)

    assert code != 0
    assert (tmp_path / "opening.md").is_file()
    assert _SAVED_PREFIX not in out
    assert "成功:" not in out
    assert "dry-runの出力の一時保存に失敗" in err
    assert "次の操作:" in err
