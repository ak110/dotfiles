# pylint: disable=useless-import-alias  # pytestのfixtureを登録する。
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._testing.wi_add_support import _cmd_add_args, _patch_cmd_add_operations, _run_public_add
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file

_DRAFT = """# 全レビューで原要求を先に判定する

原文と結果を照合する。

## 反映内容と反映先

- WI・計画・実行・文書・ユーザビリティすべてを対象とする。

## 完成条件

- 原要求を満たさない成果物は詳細判定より先に不合格にする。

## ユーザー指摘の逐語引用

> 全レビューでユーザーの原要求を先に確認して。
"""


@pytest.mark.parametrize("dry_run", [True, False])
def test_add_quoted_drafts_without_certificate(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    first = _cmd_add_args(tmp_path, _DRAFT, source="test", dry_run=dry_run)
    second = tmp_path / "other.md"
    second.write_text(_DRAFT.replace("全レビューで", "先行するレビューで", 1), encoding="utf-8")
    first.body_file.append(str(second))
    _run_public_add(first, notes, _FIXED_DT, tmp_path)

    entries = list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    if dry_run:
        assert not entries
    else:
        assert len(entries) == 2
        for entry in entries:
            assert "> 全レビューでユーザーの原要求を先に確認して。" in entry.read_text(encoding="utf-8")


@pytest.mark.parametrize("dry_run", [True, False])
def test_edit_quoted_draft_without_certificate(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    saved = _write_awi_file(notes, "legacy.md", body=_DRAFT)
    before = saved.read_bytes()
    updated = _DRAFT.replace("原文と結果を照合する。", "原文と実行結果を照合する。", 1)
    argv = _edit_body_args(tmp_path, saved.name, updated)
    if dry_run:
        argv.append("--dry-run")
    with pytest.raises(SystemExit, match="0"):
        atk.main(argv, home=tmp_path)
    if dry_run:
        assert saved.read_bytes() == before
    else:
        assert updated.strip() in saved.read_text(encoding="utf-8")


@pytest.mark.parametrize("subcommand", ["add", "edit"])
@pytest.mark.parametrize("option", ["--origin-review", "--compare-opening-file"])
def test_removed_review_options_are_rejected(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], subcommand: str, option: str
) -> None:
    with pytest.raises(SystemExit) as status:
        atk.main(["wi", subcommand, "--help"], home=tmp_path)
    assert status.value.code == 0
    assert option not in capsys.readouterr().out

    draft = tmp_path / "draft.md"
    draft.write_text(_DRAFT, encoding="utf-8")
    with pytest.raises(SystemExit) as status:
        atk.main(["wi", subcommand, "--dry-run", "--body-file", str(draft), option, str(draft)], home=tmp_path)
    assert status.value.code == 2
    assert option in capsys.readouterr().err
