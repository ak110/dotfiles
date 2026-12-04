# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

# pylint: disable=protected-access,subprocess-run-check

import pathlib
import subprocess
from collections.abc import Iterator

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add as add_module
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi import uwi as uwi_module
from agent_toolkit._atk.wi.add_validation import validate_retrospective_report
from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_add_support import (
    _add_body_input_args,
    _choice_argv,
    _cmd_add_args,
    _patch_add_git,
    _patch_cmd_add_operations,
    _prepare_notes,
    _run_public_add,
)
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import AGENT_AWI_SECTIONS as _AGENT_AWI_SECTIONS
from agent_toolkit._testing.wi_bodies import UWI_DECISION_FIELDS
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.25,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.607秒。"),
)
@pytest.mark.parametrize("outcome", ["adopted", "rejected"])
def test_run_report_sync_ignores_later_answer_and_state(tmp_path: pathlib.Path, outcome: str) -> None:
    """報告のpush後に回答・採否を未pushで追加しても、報告本体の未同期だけを検出する。"""
    notes = git_repository.init_repository(tmp_path / "notes", files={"README": "base\n"}, commit_message="base")
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    git_repository.run_git(notes, "remote", "add", "origin", str(origin))
    git_repository.run_git(notes, "push", "-u", "origin", "HEAD")
    report = notes / "2026/11/20261103-000000-001.md"
    report.parent.mkdir(parents=True)
    content = (
        "---\nstate: inbox\ntype: uwi\nsource: run-skill\nscope: my-skill\n"
        "run_skill_report: true\nrun_skill_run_id: run-1\n---\n\n# 報告\n分析した。\n\n"
        f"{uwi_module.ANSWER_HEADING}\n\n{uwi_module.ANSWER_MARKER}\n"
    )
    report.write_text(content, encoding="utf-8")
    unmatched = "報告用UWIがHEADのcommitと一致しない"
    unreached = "報告用UWIのcommitがリモートへ未到達"
    assert _gap_reason(notes) == unmatched
    git_repository.commit_all(notes, "report")
    assert _gap_reason(notes) == unreached
    git_repository.run_git(notes, "push", "origin", "HEAD")
    updated = content.replace("state: inbox", f"state: {outcome}") + "了解した。\n\n## 処理結果\n採否を記録した。\n"
    report.write_text(updated, encoding="utf-8")
    git_repository.commit_all(notes, "answer")
    assert add_module.has_synced_run_report(notes, run_id="run-1", scope="my-skill")
    missing = add_module.check_run_report_sync(notes, run_id="run-2", scope="my-skill")
    assert missing is not None and missing.reason == "報告用UWIが無い"
    assert missing.confirmed_unsynced
    assert missing.detail["candidates"] == [
        {
            "file": report.name,
            "state": outcome,
            "scope": "my-skill",
            "run_skill_report": "true",
            "run_skill_run_id": "run-1",
            "weekly_slot": None,
        }
    ]
    report.write_text(updated.replace("分析した。", "追加の分析をした。"), encoding="utf-8")
    assert _gap_reason(notes) == unmatched
    git_repository.commit_all(notes, "edit report")
    assert _gap_reason(notes) == unreached
    git_repository.run_git(notes, "push", "origin", "HEAD")
    assert add_module.has_synced_run_report(notes, run_id="run-1", scope="my-skill")


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("failed_command", ["ls-remote", "fetch"])
def test_report_sync_distinguishes_remote_failure_from_missing_report(tmp_path, monkeypatch, failed_command):
    notes = git_repository.init_repository(tmp_path / "notes", files={"README": "base\n"}, commit_message="base")
    origin = git_repository.init_bare_repository(tmp_path / "origin.git")
    git_repository.run_git(notes, "remote", "add", "origin", str(origin))
    git_repository.run_git(notes, "push", "-u", "origin", "HEAD")
    original = git_command.run

    def run(args, cwd, **kwargs):
        if args[0] == failed_command:
            raise subprocess.CalledProcessError(128, args, stderr="Connection reset by peer; token=probe-test")
        if args[0] == "ls-remote":
            return subprocess.CompletedProcess(args, 0, f"{'a' * 40}\trefs/heads/main\n", "")
        return original(args, cwd, **kwargs)

    monkeypatch.setattr(git_command, "run", run)
    gap = add_module.check_run_report_sync(notes, run_id="run-1", scope="my-skill")
    assert gap is not None and gap.reason == "リモートとの通信結果を確認できない"
    assert "Connection reset by peer" in str(gap.detail["diagnostic"])
    assert "probe-test" not in str(gap.detail["diagnostic"])


def _gap_reason(notes: pathlib.Path) -> str | None:
    """同期を確認できなかった段階の区分を返す。真偽値の判定と同じ結果になることも確かめる。  pyfltr: allow-comment"""
    gap = add_module.check_run_report_sync(notes, run_id="run-1", scope="my-skill")
    assert add_module.has_synced_run_report(notes, run_id="run-1", scope="my-skill") is (gap is None)
    if gap is not None:
        assert gap.confirmed_unsynced
    return None if gap is None else gap.reason


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("report_dir", ["2026/11", "inbox"])
def test_run_report_sync_distinguishes_unreadable_layout_from_unsaved(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, report_dir: str
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    directory = notes / report_dir
    directory.mkdir(parents=True, exist_ok=True)
    report = directory / "20261129-030000-001.md"
    report.write_text(
        "---\nstate: inbox\ntype: uwi\nsource: run-skill\nscope: my-skill\n"
        "run_skill_report: true\nrun_skill_run_id: run-1\n---\n\n# 報告\n分析した。\n",
        encoding="utf-8",
    )
    git_repository.commit_all(notes, "report")
    iterdir = pathlib.Path.iterdir

    def deny_report_dir(path: pathlib.Path) -> Iterator[pathlib.Path]:
        if path == directory:
            raise PermissionError(13, "permission denied", str(path))
        return iterdir(path)

    with monkeypatch.context() as unreadable:
        unreadable.setattr(pathlib.Path, "iterdir", deny_report_dir)
        gap = add_module.check_run_report_sync(notes, run_id="run-1", scope="my-skill")
        assert gap is not None
        assert gap.detail["path"] == str(directory)
        assert not gap.confirmed_unsynced
    assert _gap_reason(notes) is None
    absent = add_module.check_run_report_sync(notes, run_id="run-2", scope="my-skill")
    assert absent is not None and absent.confirmed_unsynced


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]])
@pytest.mark.parametrize("question_type", [[], ["--question-type=free-form"]])
def test_uwi_requires_question_type_and_rejects_free_form(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], question_type: list[str], dry_run: list[str]
) -> None:
    notes = _setup_notes(tmp_path)
    body_path = tmp_path / "body.md"
    body_path.write_text("どちらの案を採用しますか？", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            [
                "wi",
                "add",
                "--target-repo",
                "github.com/example/repo",
                "--type=uwi",
                *question_type,
                *dry_run,
                "--body-file",
                str(body_path),
            ],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("失敗: ")
    assert "--question-type=choice --choices" in err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("choice_args", [["A,B,C"], ["A", "B", "C"], ["A", "B,C"]])
def test_public_add_choice_variants(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, choice_args: list[str]) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    argv = _choice_argv(tmp_path, choice_args)
    with pytest.raises(SystemExit) as finished:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert finished.value.code == 0
    saved = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")
    parsed = frontmatter.parse_frontmatter(saved)
    assert parsed is not None
    assert parsed[0]["choices"] == "A,B,C"


@pytest.mark.parametrize("choices", ["A", " , A, ", " , "])
@pytest.mark.parametrize("dry_run", [False, True])
def test_public_add_choice_requires_two_options(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    choices: str,
    dry_run: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    argv = _choice_argv(tmp_path, [choices])
    if dry_run:
        argv.append("--dry-run")
    with pytest.raises(SystemExit) as failed:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert failed.value.code != 0
    assert "2件以上" in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "message",
    [
        "Windowsで2つの検査が終了0で完走するかを確認してもらえますか？",
        "管理者を追加しました。問題ありませんか？\n\n## 判断材料\n\nユーザーにしか決められない点: ",
        f"選びますか？\n\n## 判断材料\n\n```text\n{UWI_DECISION_FIELDS}\n```",
        f"選びますか？\n\n## 別の節\n\n{UWI_DECISION_FIELDS}",
    ],
)
def test_public_question_requires_decision_fields(tmp_path, monkeypatch, capsys, message, dry_run):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, message, source="test", entry_type=WI_TYPE_UWI, dry_run=dry_run)

    with pytest.raises(SystemExit) as failed:
        _run_public_add(args, notes, _FIXED_DT, tmp_path)

    assert failed.value.code == 1
    diagnostic = capsys.readouterr().err
    assert "ユーザーにしか決められない点:" in diagnostic
    assert "エージェントが代われない理由:" in diagnostic
    assert "確認要否の判定" in diagnostic
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_uwi_choice_question_type_is_saved_with_choices(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _prepare_notes(tmp_path, monkeypatch)

    generated = add_module.add_entries(
        notes,
        messages=["どちらの案を採用しますか？"],
        target_repo="github.com/example/repo",
        source=None,
        now=_FIXED_DT,
        entry_type=WI_TYPE_UWI,
        question_type="choice",
        choices="案A,案B",
    )

    content = (notes / "2024" / "01" / generated[0]).read_text(encoding="utf-8")
    assert "question_type: choice" in content
    assert "案A" in content
    assert "案B" in content


def test_add_entries_rejects_answer_marker_in_uwi_body(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _prepare_notes(tmp_path, monkeypatch)
    with pytest.raises(WebInputError):
        add_module.add_entries(
            notes,
            messages=[f"この方針を採用しますか？\n\n{uwi_module.ANSWER_MARKER}\n"],
            target_repo="github.com/example/repo",
            source=None,
            now=_FIXED_DT,
            entry_type=WI_TYPE_UWI,
            question_type="yes-no",
        )


def test_add_entries_rejects_answer_heading_in_uwi_body(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _prepare_notes(tmp_path, monkeypatch)
    with pytest.raises(WebInputError):
        add_module.add_entries(
            notes,
            messages=[f"この方針を採用しますか？\n\n{uwi_module.ANSWER_HEADING}\n\n未記入\n"],
            target_repo="github.com/example/repo",
            source=None,
            now=_FIXED_DT,
            entry_type=WI_TYPE_UWI,
            question_type="yes-no",
        )


@pytest.mark.parametrize("input_kind", ["editor", "body-file"])
def test_add_rejects_reserved_user_comment_heading_in_agent_environment(
    input_kind: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    repo = tmp_path / "myrepo"
    repo.mkdir()
    _patch_add_git(monkeypatch, repo)
    monkeypatch.setenv("AI_AGENT", "1")
    body = "本文\n\n## ユーザーコメント\n\nユーザーの記入"
    argv = _add_body_input_args(monkeypatch, tmp_path, body, input_kind)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 1
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    assert "ユーザーコメント節を含む本文を投入できません" in capsys.readouterr().err


@pytest.mark.parametrize("input_kind", ["editor", "body-file"])
def test_add_accepts_reserved_user_comment_heading_outside_agent_environment(
    input_kind: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    repo = tmp_path / "myrepo"
    repo.mkdir()
    _patch_add_git(monkeypatch, repo)
    for name in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
        monkeypatch.delenv(name, raising=False)
    body = "本文\n\n## ユーザーコメント\n\nユーザーの記入"
    argv = _add_body_input_args(monkeypatch, tmp_path, body, input_kind)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 0
    assert "## ユーザーコメント" in next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")


def test_add_accepts_fenced_user_comment_heading_in_agent_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    repo = tmp_path / "myrepo"
    repo.mkdir()
    _patch_add_git(monkeypatch, repo)
    monkeypatch.setenv("AI_AGENT", "1")
    body_path = tmp_path / "body.md"
    body_path.write_text(
        f"# 題名\n\n本文\n\n```markdown\n## ユーザーコメント\n```\n\n{_AGENT_AWI_SECTIONS}",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            ["wi", "add", "--source", "test", "--body-file", str(body_path)],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 0
    assert list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize(
    "scope",
    [
        "agent-toolkit:review-session",
        "agent-toolkit:review-session batch",
        *(f"agent-toolkit:{legacy_mode}" for legacy_mode in ("session-review", "session-review batch", "session-review-batch")),
        "review-session",
        "review-session batch",
    ],
)
def test_retrospective_handoff_warns_in_all_review_scopes(tmp_path, scope, capsys):
    metadata = {"scope": scope, "target_repo": "github.com/example/repo"}
    opening = "# 報告: 振り返り\n\n- 未確定: 再現しない; 検証の引き継ぎ: "
    for value in (
        "",
        "なし（次回の振り返りで同じ型が出た時に調べる）",
        "不要（次の振り返りで同じ型が出たら調べる）",
        "20261126-183408-001.md",
    ):
        validate_retrospective_report(tmp_path, opening + value, metadata)
        assert "引き継ぎ" in capsys.readouterr().err
    validate_retrospective_report(tmp_path, opening + "不要（対策の採否は原因に依存しない）（c0001）", metadata)
    validate_retrospective_report(tmp_path, "# 報告: 振り返り\n\n### 未達・持ち越し\n\n- 未確定: 記録が追記された", metadata)
    for other in ("agent-toolkit:review-session architecture", "agent-toolkit:process-wi"):
        validate_retrospective_report(tmp_path, opening, {**metadata, "scope": other})


@pytest.mark.parametrize("heading", ["### 未達・持ち越し", "### 未達・持ち越し  ", "### 未達・持ち越し ###"])
def test_retrospective_handoff_ignores_equivalent_carryover_headings(tmp_path, heading, capsys):
    metadata = {"scope": "agent-toolkit:review-session", "target_repo": "github.com/example/repo"}
    body = f"# 報告: 振り返り\n\n{heading}\n\n- 未確定: 追記された"
    validate_retrospective_report(tmp_path, body, metadata)
    assert not capsys.readouterr().err
    validate_retrospective_report(tmp_path, body + "\n\n### 他の節\n\n- 未確定: 別の問題", metadata)
    assert "引き継ぎ" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("20261126-183408-001.md", True),
        ("不要（対策の採否は原因に依存しない）", True),
        ("20261126-183408-002.md", False),
        ("不要（次の振り返りで調べる）", False),
    ],
)
@pytest.mark.parametrize("scope_in_body", [False, True])
def test_report_dry_run_and_save_check_handoff_in_effective_repo(tmp_path, monkeypatch, capsys, value, valid, scope_in_body):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    awi = notes / "2026/11/20261126-183408-001.md"
    awi.parent.mkdir(parents=True, exist_ok=True)
    awi.write_text("---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/other\n---\n\n# 調査\n", encoding="utf-8")
    body = tmp_path / "report.md"
    scope = "agent-toolkit:review-session batch"
    frontmatter_scope = f"scope: {scope}\n" if scope_in_body else ""
    body.write_text(
        f"---\ntarget_repo: github.com/example/other\n{frontmatter_scope}---\n\n# 報告: 振り返り\n\n"
        f"- 未確定: 再現しない; 検証の引き継ぎ: {value}",
        encoding="utf-8",
    )
    args = [
        "wi",
        "add",
        "--target-repo",
        "github.com/example/repo",
        "--type=uwi",
        "--question-type=report",
        *([] if scope_in_body else ["--scope", scope]),
        "--source",
        "test",
        "--body-file",
        str(body),
    ]
    for dry_run in (True, False):
        with pytest.raises(SystemExit) as result:
            atk.main([*args, *(["--dry-run"] if dry_run else [])], home=tmp_path, now=_FIXED_DT)
        assert result.value.code == 0
        if not valid:
            assert "未確定の問題の引き継ぎ" in capsys.readouterr().err
        saved = list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
        assert len(saved) == 1 + int(not dry_run)
        if not dry_run:
            parsed = frontmatter.parse_frontmatter(next(path for path in saved if path != awi).read_text(encoding="utf-8"))
            assert parsed is not None and parsed[0]["scope"] == scope
