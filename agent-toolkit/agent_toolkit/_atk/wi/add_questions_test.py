import pathlib
import subprocess
from collections.abc import Iterator
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add as add_module
from agent_toolkit._atk.wi import frontmatter, uwi_thread
from agent_toolkit._atk.wi import uwi as uwi_module
from agent_toolkit._atk.wi.constants import POST_APPROVAL_CHOICES, WI_TYPE_UWI
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_add_support import (
    _add_body_input_args,
    _choice_argv,
    _patch_add_git,
    _patch_cmd_add_operations,
    _prepare_notes,
)
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import AGENT_AWI_SECTIONS as _AGENT_AWI_SECTIONS
from agent_toolkit._testing.wi_bodies import question_json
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
    assert "--question-file" in err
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
    assert "choices" not in parsed[0]
    (post,) = uwi_thread.parse(parsed[1]).posts
    assert [choice.label for choice in post.choices] == ["A", "B", "C"]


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


def _run_question_add(
    tmp_path: pathlib.Path, *, dry_run: bool = False, question: str = "どの案を選びますか？", **fields: Any
) -> None:
    """sourceのある質問を`--question-file`で公開CLIから投入する。  pyfltr: allow-comment"""
    path = tmp_path / "question.json"
    path.write_text(question_json(question, **fields), encoding="utf-8")
    argv = [
        "wi",
        "add",
        "--target-repo",
        "github.com/example/repo",
        "--type=uwi",
        "--source",
        "test",
        "--question-file",
        str(path),
    ]
    if dry_run:
        argv.append("--dry-run")
    try:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    except SystemExit as error:
        if error.code != 0:
            raise


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "fields",
    [
        {"question": "Windowsで2つの検査が終了0で完走するかを確認してもらえますか？", "reason": None, "verification": None},
        {"question": "管理者を追加しました。問題ありませんか？", "reason": ""},
        {"question": "選びますか？", "reason": "どちらも仕様を満たすため、選好を尋ねる。"},
        {"question": "選びますか？", "reason": None, "body": "尋ねる理由: [出所: なし] 選好を尋ねる。"},
    ],
)
def test_public_question_requires_decision_fields(tmp_path, monkeypatch, capsys, fields, dry_run):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)

    with pytest.raises(SystemExit) as failed:
        _run_question_add(tmp_path, dry_run=dry_run, **fields)

    assert failed.value.code == 1
    diagnostic = capsys.readouterr().err
    assert "尋ねる理由（reason）" in diagnostic
    assert "出所の印" in diagnostic
    assert "確認要否の判定" in diagnostic
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


_STATE_QUESTION_REASON = "[出所: なし] 仕事の環境のdotfilesの版は、仕事の環境へエージェントから接続できないため確かめられない。"


@pytest.mark.parametrize("dry_run", [False, True])
def test_public_question_without_how_to_check_is_rejected_with_both_forms(tmp_path, monkeypatch, capsys, dry_run):
    """2026-12-08、状態を尋ねるUWIが確かめ方を書かずに保存され、ユーザーが確認手順を求めた。  pyfltr: allow-comment"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)

    with pytest.raises(SystemExit) as failed:
        _run_question_add(
            tmp_path, dry_run=dry_run, question="更新済みですか？", reason=_STATE_QUESTION_REASON, verification=None
        )

    assert failed.value.code == 1
    diagnostic = capsys.readouterr().err
    assert "確かめ方（verification）" in diagnostic and "尋ねる理由" not in diagnostic.split("次の操作")[0]
    assert "そのまま貼り付けて実行できるコマンド" in diagnostic and "`不要（<理由>）`" in diagnostic
    assert "ユーザーへ操作を依頼する場合" in diagnostic
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize(
    "how_to_check",
    ["各環境で `atk --version` を実行し、2.352.0以降なら「はい」。", "不要（選好を尋ねる問い）。"],
)
def test_public_question_accepts_either_form_of_how_to_check(tmp_path, monkeypatch, how_to_check):
    _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    _run_question_add(
        tmp_path, dry_run=True, question="更新済みですか？", reason=_STATE_QUESTION_REASON, verification=how_to_check
    )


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
    ("question", "point", "reason", "source"),
    [
        (
            "統合前にCI全体を待ちますか？",
            "統合の待ち時間と、push後のCI失敗による公開の遅れのどちらを受け入れるかという選好。12月5日にユーザーが「待たない」側を選んでいる。",
            "どちらの運用も機能としては成り立ち、待ち時間と遅れの重み付けは試験では決まらない。過去のユーザー判断を変えるため、エージェントだけでは確定できない。",
            "技術案の了承: 12月5日の回答",
        ),
        (
            "是正の未処理がない場合を完了の停止から外しますか？",
            "完了・終了を止める対象から、是正と結び付く未処理記録がないケースを外してよいか。",
            "限定版では当初の完了条件より止められる範囲が狭くなり、元の事例が解決する保証はありません。",
            "当初の完成条件",
        ),
    ],
)
@pytest.mark.parametrize("declared", [True, False])
def test_public_add_rejects_technical_or_missing_origin(
    tmp_path, monkeypatch, capsys, question, point, reason, source, declared
):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    prefix = f"[出所: {source}] " if declared else ""
    with pytest.raises(SystemExit) as failed:
        _run_question_add(
            tmp_path, question=question, body=point, reason=f"{prefix}{reason}", verification="不要（判断を尋ねるため）"
        )
    assert failed.value.code == 1
    assert "出所" in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize(
    ("question", "origin", "reason"),
    [
        ("バックアップを完全に削除してよいですか？", "なし", "削除を取り消せず、承認が必要です。"),
        ("通知先のアドレスは何ですか？", "なし", "通知先は未登録でユーザーしか知りません。"),
        ("一覧の初期表示を名前順に変えてよいですか？", "ユーザー要件: 初回の回答で指定した日付順を変更", "使い方によります。"),
    ],
)
def test_public_add_accepts_user_decision(tmp_path, monkeypatch, question, origin, reason):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    _run_question_add(
        tmp_path, question=question, reason=f"[出所: {origin}] {reason}", verification="不要（ユーザーの判断か入力）"
    )
    assert list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize(
    ("source", "scope", "run_skill", "record", "expected"),
    [
        ("agent", "agent-toolkit:implement", False, None, True),
        ("agent", "agent-toolkit:process-wi single-lane", False, None, False),
        ("agent", "agent-toolkit:process-wi all-repos", False, None, False),
        ("process-loop", None, False, {"status": "agent_decides", "reason": "検査を保って別の手段を選べる。"}, False),
        ("process-loop", None, False, {"status": "ask_user", "reason": ""}, False),
        ("process-loop-audit", None, False, "ask_user", False),
        ("process-loop", None, False, {"status": "ask_user", "reason": "ユーザーが外部公開の可否を決める。"}, True),
        ("run-skill", None, False, {"status": "unavailable", "reason": "判定担当を起動できなかった。"}, True),
        ("agent", None, True, None, False),
    ],
)
def test_autonomous_cli_records_question_review(tmp_path, monkeypatch, capsys, source, scope, run_skill, record, expected):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CODEX_CI", "1")
    if run_skill:
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "synthetic-run")
    metadata = {} if record is None else {"question_review": record}
    path = tmp_path / "question.json"
    path.write_text(question_json(frontmatter=metadata), encoding="utf-8")
    argv = [
        "wi",
        "add",
        "--target-repo",
        "github.com/example/repo",
        "--type=uwi",
        "--source",
        source,
        "--question-file",
        str(path),
    ]
    if scope is not None:
        argv += ["--scope", scope]
    if expected:
        try:
            atk.main(argv, home=tmp_path, now=_FIXED_DT)
        except SystemExit as result:
            assert result.code == 0
        saved = list(notes.glob("2024/01/*.md"))
        assert len(saved) == 1
        if record is not None:
            parsed = frontmatter.parse_frontmatter(saved[0].read_text(encoding="utf-8"))
            assert parsed is not None and parsed[0]["question_review"] == record
    else:
        with pytest.raises(SystemExit) as failed:
            atk.main(argv, home=tmp_path, now=_FIXED_DT)
        assert failed.value.code == 1
        assert "question_review" in capsys.readouterr().err
        assert not list(notes.glob("2024/01/*.md"))


@pytest.mark.parametrize("question_type", ["report", "post-approval"])
def test_autonomous_cli_reports_do_not_require_question_review(tmp_path, monkeypatch, question_type):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CODEX_CI", "1")
    body_file = tmp_path / "report.md"
    body_file.write_text("# 報告: 動作確認\n\n検査結果を記録しました。\n", encoding="utf-8")
    argv = [
        "wi",
        "add",
        "--type=uwi",
        "--target-repo",
        "github.com/example/repo",
        "--source=process-loop",
        "--question-type",
        question_type,
        "--body-file",
        str(body_file),
    ]
    try:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    except SystemExit as result:
        assert result.code == 0
    assert len(list(notes.glob("2024/01/*.md"))) == 1


@pytest.mark.parametrize("delegated", [False, True])
def test_active_process_wi_checks_each_question_even_with_generic_source(tmp_path, monkeypatch, capsys, delegated):
    from agent_toolkit._atk.wi import add_question_review

    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CODEX_CI", "1")
    monkeypatch.setenv("CODEX_THREAD_ID", "synthetic-process-wi")
    owner = "synthetic-owner" if delegated else "synthetic-process-wi"
    if delegated:
        monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", owner)
    else:
        monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setattr(
        add_question_review.session_state, "read_state", lambda session: {"process_wi_skill_invoked": session == owner}
    )
    first = tmp_path / "first.json"
    first.write_text(
        question_json(frontmatter={"question_review": {"status": "ask_user", "reason": "操作の承認が必要。"}}),
        encoding="utf-8",
    )
    second = tmp_path / "second.json"
    second.write_text(question_json(question="公開を承認しますか？"), encoding="utf-8")
    argv = [
        "wi",
        "add",
        "--type=uwi",
        "--target-repo",
        "github.com/example/repo",
        "--source=agent",
        "--question-file",
        str(first),
        "--question-file",
        str(second),
    ]
    with pytest.raises(SystemExit) as failed:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert failed.value.code == 1
    assert "question_review" in capsys.readouterr().err
    assert not list(notes.glob("2024/01/*.md"))


def test_non_report_post_approval_is_saved_without_question_review(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_CI", "1")
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    question_file = tmp_path / "post-approval.json"
    question_file.write_text(
        question_json(
            "隔離試験で行った対応は問題ありませんか？",
            choices=tuple(POST_APPROVAL_CHOICES),
            title="隔離試験で行った対応",
            question_type="post-approval",
        ),
        encoding="utf-8",
    )
    argv = [
        "wi",
        "add",
        "--type=uwi",
        "--target-repo",
        "github.com/example/repo",
        "--source=process-loop",
        "--question-file",
        str(question_file),
    ]
    try:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    except SystemExit as result:
        assert result.code == 0
    saved = list(notes.glob("2024/01/*.md"))
    assert len(saved) == 1
    parsed = frontmatter.parse_frontmatter(saved[0].read_text(encoding="utf-8"))
    assert parsed is not None and parsed[0]["question_type"] == "post-approval"
    assert "question_review" not in parsed[0]
