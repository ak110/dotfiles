from __future__ import annotations

import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add_cli
from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
from agent_toolkit._testing import plan_fixture
from agent_toolkit._testing.wi_add_support import (
    _cmd_add_args,
    _patch_cmd_add_operations,
    _run_public_add,
    _with_cause,
)
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY as _AGENT_AWI_BODY
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file

_RECORD = plan_fixture.cause_record()
_PREVIOUS_TABLE = plan_fixture.rows_table(
    ("直接的原因", "原因分析の根拠", "対策", "類似見直し観点", "再発防止策"), plan_fixture.BUG_FILLER
)


@pytest.mark.parametrize(
    "section",
    [
        _RECORD,
        "誤った設定値を訂正し、期待した値で再検証した。",
        plan_fixture.legacy_cause_tables(),
        _PREVIOUS_TABLE,
        "- 再発防止: 手順を整理して不要な検査を撤去する。",
    ],
    ids=["structured", "freeform_prose", "legacy_tables", "previous_table", "freeform_prevention"],
)
@pytest.mark.parametrize("agent", [False, True])
@pytest.mark.parametrize("operation", ["add", "edit"])
def test_public_add_and_edit_accept_freeform_cause_analysis_without_warnings(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    section: str,
    operation: str,
    *,
    agent: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    for variable in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
        monkeypatch.delenv(variable, raising=False)
    if agent:
        monkeypatch.setenv("CLAUDECODE", "1")
    body = f"# 表題\n\n説明\n\n## 反映内容と反映先\n対象\n\n## 原因分析\n\n{section}\n"
    args = _cmd_add_args(tmp_path, body, source="test", dry_run=True)

    if operation == "add":
        _run_public_add(args, notes, _FIXED_DT, tmp_path)
    else:
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        _write_awi_file(notes, "cause.md", source="test")
        with pytest.raises(SystemExit) as finished:
            atk.main(["wi", "edit", "cause.md", "--body-file", args.body_file[0], "--dry-run"], home=tmp_path)
        assert finished.value.code == 0

    capture = capsys.readouterr()
    assert "成功:" in capture.out
    assert "原因分析の書式" not in capture.err


@pytest.mark.parametrize(
    ("value", "dry_run"),
    [
        ("未確定。調査を後続へ分ける", False),
        ("**調査中**", True),
        ("`不明`", False),
        ("未特定（再現待ち）", False),
    ],
)
def test_add_accepts_undetermined_cause_in_awi(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
    dry_run: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")

    _run_public_add(
        _cmd_add_args(tmp_path, _with_cause(_AGENT_AWI_BODY, value), source="test", dry_run=dry_run),
        notes,
        _FIXED_DT,
        tmp_path,
    )

    assert "原因が未確定のまま保存しようとした" not in capsys.readouterr().err
    if dry_run:
        assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    else:
        assert len(list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))) == 1


@pytest.mark.parametrize(
    "material",
    [
        "| 項目 | 内容 |\n| --- | --- |\n| 直接的原因 | 調査中 |\n",
        "- **原因**: 未確定（再現待ち）\n",
    ],
    ids=["saved-table-row", "record-line"],
)
def test_add_saves_undetermined_cause_in_uwi(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    material: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")

    args = _cmd_add_args(tmp_path, "", source="test", entry_type=WI_TYPE_UWI)
    question = tmp_path / "question.json"
    question.write_text(
        question_json(
            "どちらを選ぶか？",
            body=material,
            frontmatter={"question_review": {"status": "unavailable", "reason": "テストのため送信前レビューを省略"}},
        ),
        encoding="utf-8",
    )
    args.body_file, args.question_file, args.question_type = None, [str(question)], None
    add_cli.cmd_add(args, notes, _FIXED_DT, tmp_path)

    assert "原因が未確定のまま保存しようとした" not in capsys.readouterr().err
    assert list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize(
    ("source", "analysis", "warn_draft", "warn_start"),
    [
        ("test", "## 原因分析\n原因: 設定", True, True),
        ("test", "## 原因分析\n再発防止: ", True, True),
        ("test", "## 原因分析\n- **再発防止:** 別の入口 → 共通の検査", False, False),
        ("test", "", False, True),
        ("revert", "## 原因分析\n原因: 設定", False, False),
    ],
)
def test_bug_prevention_notice_before_submission(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
    analysis: str,
    *,
    warn_draft: bool,
    warn_start: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    body = f"{_AGENT_AWI_BODY}\n\n{analysis}\n"
    for dry_run in (True, False):
        args = _cmd_add_args(tmp_path, f"---\nkind: bug\n---\n\n{body}", source=source, dry_run=dry_run)
        _run_public_add(args, notes, _FIXED_DT, tmp_path)
        assert ("再発防止:" in capsys.readouterr().err) == warn_draft

    [path] = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    draft = tmp_path / "edit.md"
    draft.write_text(body + "\n補足\n", encoding="utf-8")
    for options in (["--dry-run"], []):
        with pytest.raises(SystemExit) as edited:
            atk.main(["wi", "edit", path.name, "--body-file", str(draft), *options], home=tmp_path)
        assert edited.value.code == 0
        assert ("再発防止:" in capsys.readouterr().err) == warn_draft
    with pytest.raises(SystemExit) as started:
        atk.main(["wi", "start-processing", path.name], home=tmp_path)
    assert started.value.code == 0
    assert ("再発防止:" in capsys.readouterr().err) == warn_start


def test_defect_origin_is_asked_when_saving_starting_and_adopting(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "11111111-2222-4333-8444-555555555555")
    cause = "## 原因分析\n\n- 再発防止: 別の入口 → 共通の検査\n"
    lines = "- 持ち込んだAWI: 不明\n- 見つかり方: 点検\n"

    def asked(*arguments: str) -> bool:
        with pytest.raises(SystemExit) as finished:
            atk.main(["wi", *arguments], home=tmp_path)
        shown = capsys.readouterr()
        assert finished.value.code == 0, shown.err
        return "`持ち込んだAWI: " in shown.err

    args = _cmd_add_args(tmp_path, f"---\nkind: bug\n---\n\n{_AGENT_AWI_BODY}\n\n{cause}", source="test")
    _run_public_add(args, notes, _FIXED_DT, tmp_path)
    assert "`持ち込んだAWI: " in capsys.readouterr().err
    [path] = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    assert asked("start-processing", path.name)
    draft = tmp_path / "append.md"
    draft.write_text("## 追記\n\n補足\n", encoding="utf-8")
    assert asked("edit", path.name, "--append", "--body-file", str(draft), "--dry-run")
    assert asked("edit", path.name, "--append", "--body-file", str(draft))
    assert asked("adopt", path.name, "--note", "直した")
    assert asked("return-to-inbox", path.name, "--state", "adopted") is False
    draft.write_text(f"## 追記: 原因\n\n{lines}", encoding="utf-8")
    assert not asked("edit", path.name, "--append", "--body-file", str(draft), "--dry-run")
    assert not asked("edit", path.name, "--append", "--body-file", str(draft))
    assert not asked("start-processing", path.name)


@pytest.mark.parametrize(("kind", "heading"), [("bug", "### 原因分析"), ("feature", "### 原因分析"), ("bug", "")])
@pytest.mark.parametrize(
    ("lines", "missing"),
    [
        ("", "持ち込んだAWI・見つかり方"),
        ("- 持ち込んだAWI: 採用した変更の不備ではない", "見つかり方"),
        ("- 見つかり方: 点検", "持ち込んだAWI"),
        ("- 持ち込んだAWI: 採用した変更の不備ではない\n- 見つかり方: 点検", ""),
    ],
)
def test_save_checks_each_problem(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    heading: str,
    lines: str,
    missing: str,
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    analysis = (
        f"- 期待: 記入漏れを警告する。\n\n{heading}\n\n下の2件を調べた。\n\n#### 一覧\n\n- 期待: 件数が合う\n- 再発防止: 件数を検査する\n"
        "- 持ち込んだAWI: 不明\n- 見つかり方: 点検\n\n#### 詳細\n\n- 期待: 内容が合う\n- 再発防止: 内容を検査する\n"
        f"{lines}\n\n### 補足\n\n- 期待: 保存できる。\n"
    )
    body = f"{_AGENT_AWI_BODY}\n\n## 追記: 表示\n\n{analysis}"

    def check() -> None:
        error = capsys.readouterr().err
        prefix = "不具合のAWIに記入がない: "
        if missing:
            assert prefix + missing in error
        else:
            assert prefix not in error

    for dry_run in (True, False):
        args = _cmd_add_args(tmp_path, f"---\nkind: {kind}\n---\n\n{body}", source="test", dry_run=dry_run)
        _run_public_add(args, notes, _FIXED_DT, tmp_path)
        check()
    [path] = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    draft = tmp_path / "edit.md"
    for action, content in [([], body + "\n補足\n"), (["--append"], "## 追記: 修正\n\n" + analysis)]:
        draft.write_text(content, encoding="utf-8")
        for options in (["--dry-run"], []):
            with pytest.raises(SystemExit) as edited:
                atk.main(["wi", "edit", path.name, "--body-file", str(draft), *action, *options], home=tmp_path)
            assert edited.value.code == 0, capsys.readouterr().err
            check()
