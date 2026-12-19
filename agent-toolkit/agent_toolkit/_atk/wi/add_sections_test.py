from __future__ import annotations

import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add as add_module
from agent_toolkit._atk.wi import add_cli, frontmatter, uwi_thread
from agent_toolkit._atk.wi import cli_input as _wi_cli_input
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi as uwi_module
from agent_toolkit._atk.wi.constants import POST_APPROVAL_CHOICES, WI_TYPE_UWI
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_add_support import (
    _cmd_add_args,
    _patch_cmd_add_operations,
    _run_public_add,
)
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY as _AGENT_AWI_BODY
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes


def test_public_add_post_approval_uses_fixed_choices(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    question = tmp_path / "question.json"
    question.write_text(question_json("実施した対応で問題ありませんか？", ()), encoding="utf-8")
    argv = ["wi", "add", "--target-repo", "github.com/example/repo", "--type=uwi", "--source=test"]
    with pytest.raises(SystemExit) as finished:
        atk.main([*argv, "--question-type=post-approval", "--question-file", str(question)], home=tmp_path, now=_FIXED_DT)
    assert finished.value.code == 0
    paths = list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    assert len(paths) == 1
    parsed = frontmatter.parse_frontmatter(paths[0].read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["question_type"] == "post-approval"
    assert "choices" not in parsed[0]
    (post,) = uwi_thread.parse(parsed[1]).posts
    assert tuple(choice.label for choice in post.choices) == POST_APPROVAL_CHOICES


def test_add_dry_run_validates_without_side_effects(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--dry-run`は入力を検証し、保存・同期・commitを行わない。"""
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main")
    before_head = git_repository.commit_all(notes, "base")
    before_files = sorted(path.relative_to(notes) for path in notes.rglob("*") if ".git" not in path.parts)
    monkeypatch.setattr(add_module, "resolve_add_target", lambda _value: ("github.com/example/repo", None))

    def reject_side_effect(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("dry-runでremote同期またはcommitを実行しました")

    monkeypatch.setattr(_wi_sync, "pull", reject_side_effect)
    monkeypatch.setattr(_wi_sync, "commit_and_push", reject_side_effect)

    _run_public_add(_cmd_add_args(tmp_path, "本文", dry_run=True), notes, _FIXED_DT, tmp_path)

    after_head = git_repository.git_output(notes, "rev-parse", "HEAD")
    after_files = sorted(path.relative_to(notes) for path in notes.rglob("*") if ".git" not in path.parts)
    assert "成功: 投入前の検証が成立した（--dry-runのため保存していない）" in capsys.readouterr().out
    assert after_files == before_files
    assert after_head == before_head


def test_add_dry_run_rejects_invalid_input(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "質問", entry_type=WI_TYPE_UWI, dry_run=True)
    args.question_type = "choice"

    with pytest.raises(SystemExit) as exc_info:
        _run_public_add(args, notes, _FIXED_DT, tmp_path)

    assert exc_info.value.code == 1
    assert "質問には選択肢が2つ以上必要です" in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_add_dry_run_reports_all_reserved_uwi_markup(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    body = (
        f"どちらの案を採用しますか？\n{uwi_module.ANSWER_MARKER}\n"
        f"{uwi_module.QUESTION_HEADING}\n{uwi_module.ANSWER_HEADING}\n記入済みの回答"
    )
    args = _cmd_add_args(tmp_path, body, entry_type=WI_TYPE_UWI, dry_run=True)

    with pytest.raises(SystemExit) as exc_info:
        _run_public_add(args, notes, _FIXED_DT, tmp_path)

    assert exc_info.value.code == 1
    error = capsys.readouterr().err
    assert "回答欄マーカー" in error
    assert "見出し（## 質問）" in error
    assert "見出し（## 回答）" in error
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_add_accepts_freeform_agent_awi_and_rejects_unfilled_placeholder(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)

    _run_public_add(
        _cmd_add_args(tmp_path, "# 自由形式の要求\n\n概要と完了基準だけを簡潔に記す。", source="test", dry_run=True),
        notes,
        _FIXED_DT,
        tmp_path,
    )
    assert "成功:" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc_info:
        _run_public_add(
            _cmd_add_args(tmp_path, "# 原稿\n\n{{未記入}}\n", source="test", dry_run=True), notes, _FIXED_DT, tmp_path
        )
    assert exc_info.value.code == 1
    assert "未置換のプレースホルダー" in capsys.readouterr().err


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("editor", [False, True])
def test_add_accepts_colloquial_and_dash_without_warnings(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
    editor: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    body = _AGENT_AWI_BODY + "\n説明\u2014補足。すぐ\u6765\u3044。\n"
    draft = "---\nkind: feature\n---\n" + body
    args = _cmd_add_args(tmp_path, draft, source="test", dry_run=dry_run)
    if editor:
        args.body_file = None
        monkeypatch.setattr(_wi_cli_input, "collect_message_via_editor", lambda: draft)
        add_cli.cmd_add(args, notes, _FIXED_DT, tmp_path)
    else:
        _run_public_add(args, notes, _FIXED_DT, tmp_path)
    captured = capsys.readouterr()
    assert not captured.err
    saved = list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    if dry_run:
        assert not saved
        assert "保存していない" in captured.out
    else:
        assert len(saved) == 1
        assert body in saved[0].read_text(encoding="utf-8")


def test_add_dry_run_rejects_batch(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    body_path = tmp_path / "body.md"
    body_path.write_text("本文", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "add", "--batch", "--dry-run", "--body-file", str(body_path)], home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 2
    assert "--dry-runは--batchと併用できません" in capsys.readouterr().err
