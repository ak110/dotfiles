import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._atk.wi import uwi
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._atk.wi.mutations import content as mutation_content
from agent_toolkit._testing import plan_fixture
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY
from agent_toolkit._testing.wi_entry_files import entry_path as _fixed_path
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args, _next_action_lines
from agent_toolkit._testing.wi_mutations_support import _write_uwi_entry
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file


@pytest.mark.parametrize(
    ("coverage", "cause_changes", "warned"),
    [
        ("- **再発防止:** 被覆: `AGENTS.md`「CI: `verify` で保護」", True, True),
        ("- 再発防止: 被覆（既存の規範に定めた。）", True, True),
        ("- 再発防止: 被覆: `feature_test.py`で観測した。", True, False),
        ("- 再発防止: 被覆: `docs/case.md`:12 の実測結果。", True, False),
        ("- 再発防止: 被覆: claude:ab12cd34-ea31:25 の観測。", True, False),
        ("- 再発防止: 被覆: CI: `verify` の成功を確認した。", True, False),
        ("- 再発防止: 被覆: 根拠なし。", False, False),
    ],
)
def test_edit_reports_coverage_warning_only_for_changed_cause(tmp_path, monkeypatch, capsys, coverage, cause_changes, warned):
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    record = plan_fixture.cause_record()
    changed = record.replace(plan_fixture.cause_record_line("再発防止"), coverage)
    old = record if cause_changes else changed
    body = "# 表題\n\n説明\n\n## 反映内容と反映先\n対象\n\n## 原因分析\n\n"
    path = _write_awi_file(notes, "fb-001.md", body=body + old, source="test")
    with pytest.raises(SystemExit) as finished:
        atk.main(_edit_body_args(tmp_path, "fb-001.md", body.replace("対象", "更新対象") + changed), home=tmp_path)
    assert finished.value.code == 0
    assert coverage in path.read_text(encoding="utf-8")
    assert ('<atk-auto source="prevention_coverage" kind="warn">' in capsys.readouterr().err) is warned


class TestEditBodyFile:
    def test_target_repo_is_normalized_and_existing_frontmatter_lines_are_preserved(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _fixed_path(notes, "fb-001.md")
        path.write_text(
            "---\nstate: inbox\n# 保持するコメント\ntarget_repo: old.example/a/b\n\n"
            "target_repo: old.example/a/b\ntype: awi\nsource: manual\n---\n\n編集前\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        message = f"---\ntarget_repo: https://github.com/Example/Repo.git\n---\n\n{AGENT_AWI_BODY}\n編集後"

        with pytest.raises(SystemExit) as exc_info:
            atk.main(_edit_body_args(tmp_path, "fb-001.md", message), home=tmp_path)

        assert exc_info.value.code == 0
        parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        assert parsed[0] == {
            "state": "inbox",
            "target_repo": "github.com/example/repo",
            "type": "awi",
            "source": "manual",
        }
        assert parsed[1] == f"\n{AGENT_AWI_BODY}\n編集後\n"

    @pytest.mark.parametrize(
        ("message", "exit_code", "error_fragment"),
        [
            ("---\ntype: uwi\n---\n\n本文", 2, "typeは変更できない"),
            ("---\nscope: item\n---\n\n本文", 1, "AWIでは指定できない"),
            (" \n-\n ", 1, "実質空"),
        ],
    )
    def test_awi_rejects_invalid_message(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        message: str,
        exit_code: int,
        error_fragment: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "fb-001.md", body="編集前")
        original = path.read_text(encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(_edit_body_args(tmp_path, "fb-001.md", message), home=tmp_path)

        assert exc_info.value.code == exit_code
        assert error_fragment in capsys.readouterr().err
        assert path.read_text(encoding="utf-8") == original

    def test_positional_message_is_rejected_without_modifying_entry(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "fb-001.md", body="編集前")
        message_file = tmp_path / "message.txt"
        message_file.write_text("編集後", encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "edit", "fb-001.md", str(message_file)], home=tmp_path)

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert "余った位置引数:" in captured.err
        assert "Traceback" not in captured.err
        assert path.read_text(encoding="utf-8").endswith("\n編集前\n")

    def test_empty_uwi_question_is_rejected_on_add_and_edit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        add_body = tmp_path / "add-body.md"
        add_body.write_text("", encoding="utf-8")

        with pytest.raises(SystemExit) as add_exit:
            atk.main(
                [
                    "wi",
                    "add",
                    "--target-repo",
                    "github.com/example/foo",
                    "--type=uwi",
                    "--question-type=yes-no",
                    "--body-file",
                    str(add_body),
                ],
                home=tmp_path,
                now=_FIXED_DT,
            )
        assert add_exit.value.code == 1
        filename = f"{_FIXED_DT:%Y%m%d-%H%M%S}-001.md"
        assert not list(notes.rglob("*.md"))
        assert "UWIの質問の冒頭が空です" in capsys.readouterr().err

        path = _write_uwi_entry(notes, filename)
        original = path.read_bytes()
        with pytest.raises(SystemExit) as edit_exit:
            atk.main(_edit_body_args(tmp_path, filename, ""), home=tmp_path)

        assert edit_exit.value.code == 1
        captured = capsys.readouterr()
        assert "UWIの質問の冒頭が空です" in captured.err
        assert "Traceback" not in captured.err
        assert path.read_bytes() == original


@pytest.mark.parametrize(
    ("reserved_key", "reserved_value", "expected_route"),
    [
        ("depends_on", "[other.md]", "atk wi set-dependencies"),
        ("cooldown_until", "2026-08-15T00:00:00+00:00", "--cooldown-until"),
        ("effect_check", "confirmed", "atk wi effect-check"),
        ("target_commit", "b" * 40, "target_commitを除き、調べ直した基点は--draft-base BRANCH OIDで指定する"),
        ("plan_file", "/tmp/plan.md", "plan_fileを除いて"),
    ],
)
def test_edit_reserved_key_rejection_names_alternative_route(
    reserved_key: str,
    reserved_value: str,
    expected_route: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "fb-001.md")
    original = path.read_text(encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    message = f"---\n{reserved_key}: {reserved_value}\n---\n\n編集後"

    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb-001.md", message), home=tmp_path)

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert f"{reserved_key}は予約キー" in err
    next_actions = _next_action_lines(err)
    assert len(next_actions) == 1
    assert expected_route in next_actions[0]
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("message", "expected_values"),
    [
        ("---\nquestion_type: invalid\n---\n\n変更後", ("choice", "yes-no", "free-form")),
        ("---\nquestion_type: choice\nchoices:\n---\n\n変更後", ("choices",)),
    ],
)
def test_uwi_invalid_question_metadata_names_accepted_values(
    message: str,
    expected_values: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _write_uwi_entry(notes, "uwi-001.md")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "uwi-001.md", message), home=tmp_path)

    assert exc_info.value.code == 1
    next_actions = _next_action_lines(capsys.readouterr().err)
    assert len(next_actions) == 1
    for value in expected_values:
        assert value in next_actions[0]


def test_edit_keeps_existing_free_form_and_rejects_new_free_form(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    stored_free_form = _write_uwi_entry(notes, "uwi-free.md")
    stored_choice = _write_uwi_entry(
        notes,
        "uwi-choice.md",
        frontmatter="target_repo: github.com/example/foo\ntype: uwi\nquestion_type: choice\nchoices: [A, B]",
    )
    original_choice = stored_choice.read_text(encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as kept:
        atk.main(_edit_body_args(tmp_path, "uwi-free.md", "変更後の質問ですか？"), home=tmp_path)
    assert kept.value.code == 0
    assert "変更後の質問ですか？" in stored_free_form.read_text(encoding="utf-8")
    assert "question_type: free-form" in stored_free_form.read_text(encoding="utf-8")
    capsys.readouterr()

    with pytest.raises(SystemExit) as rejected:
        atk.main(
            _edit_body_args(tmp_path, "uwi-choice.md", "---\nquestion_type: free-form\n---\n\n変更後の質問ですか？"),
            home=tmp_path,
        )
    assert rejected.value.code == 1
    assert "free-form" in capsys.readouterr().err
    assert stored_choice.read_text(encoding="utf-8") == original_choice


def test_uwi_edit_with_broken_stored_structure_points_to_show(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    path = _fixed_path(notes, "uwi-001.md")
    path.write_text(
        f"---\nstate: inbox\ntarget_repo: github.com/example/foo\ntype: uwi\nquestion_type: free-form\n---\n\n"
        f"{uwi.QUESTION_HEADING}\n\n質問\n",
        encoding="utf-8",
    )
    original = path.read_text(encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "uwi-001.md", "変更後の質問"), home=tmp_path)

    assert exc_info.value.code == 1
    next_actions = _next_action_lines(capsys.readouterr().err)
    assert len(next_actions) == 1
    assert "atk wi show uwi-001.md" in next_actions[0]
    assert path.read_text(encoding="utf-8") == original


def test_editor_failure_keeps_entry_and_names_retry_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """エディターが非0で終わった場合は、失敗行と再実行の手段を示す。"""
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "fb-001.md")
    original = path.read_text(encoding="utf-8")
    monkeypatch.setenv("EDITOR", "fake-editor")
    fallback = _make_subprocess_fake([])

    def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
        if cmd[0] == "fake-editor":
            return subprocess.CompletedProcess(cmd, returncode=1)
        return fallback(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "edit", "fb-001.md"], home=tmp_path)

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err
    next_actions = _next_action_lines(err)
    assert len(next_actions) == 1
    assert "atk wi edit fb-001.md --body-file" in next_actions[0]
    assert path.read_text(encoding="utf-8") == original


def test_terminal_state_edit_rejection_guides_to_accepted_hold_form(tmp_path: pathlib.Path) -> None:
    with pytest.raises(_wi_web_input.WebInputError) as raised:
        mutation_content.edit_entry_content(tmp_path, state="adopted", filename="20260930-000000-001.md", content="本文")

    next_action = raised.value.next_action
    assert "`atk wi hold <ファイル名> --state <adopted|rejected>`" in next_action
    parser = atk._build_parser()  # pylint: disable=protected-access
    parser.parse_args(["wi", "hold", "20260930-000000-001.md", "--state", "adopted"])

    with pytest.raises(SystemExit):
        parser.parse_args(["wi", "hold", "20260930-000000-001.md", "--state"])


def test_record_observation_updates_needs_verify_without_modifying_user_comment(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_toolkit._atk.serve.wi_operations import _awaiting_observation  # pylint: disable=import-outside-toplevel

    notes = _setup_notes(tmp_path)
    path = _write_awi_file(
        notes, "fb-001.md", body="## 反映後の観測だけが残る\n\n旧記録\n\n## ユーザーコメント\n\nユーザーの記入"
    )
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    details = tmp_path / "observation.md"
    details.write_text("- 残る完成条件: 配備先で新しい挙動を確認する", encoding="utf-8")

    assert not _awaiting_observation("awi", "inbox", path.read_text(encoding="utf-8"))
    for resume in ("needs-verify", "reimplement"):
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", "record-observation", path.name, resume, "--body-file", str(details)], home=tmp_path)
        assert result.value.code == 0
        saved = path.read_text(encoding="utf-8")
        assert _awaiting_observation("awi", "inbox", saved) is (resume == "needs-verify")
        assert "state: inbox" in saved
        assert "旧記録" in saved and saved.endswith("## ユーザーコメント\n\nユーザーの記入\n")
