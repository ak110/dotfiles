import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._atk.wi import readiness, uwi
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._atk.wi.mutations import content as mutation_content
from agent_toolkit._atk.wi.mutations import entry_edit
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY
from agent_toolkit._testing.wi_entry_files import entry_path as _fixed_path
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args, _next_action_lines
from agent_toolkit._testing.wi_mutations_support import _write_uwi_entry
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file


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
        assert "UWIの本文が空です" in capsys.readouterr().err

        path = _write_uwi_entry(notes, filename)
        original = path.read_bytes()
        with pytest.raises(SystemExit) as edit_exit:
            atk.main(_edit_body_args(tmp_path, filename, ""), home=tmp_path)

        assert edit_exit.value.code == 1
        captured = capsys.readouterr()
        assert "UWIの本文が空です" in captured.err
        assert "Traceback" not in captured.err
        assert path.read_bytes() == original


@pytest.mark.parametrize(
    ("reserved_key", "reserved_value", "expected_route"),
    [
        ("depends_on", "[other.md]", "atk wi set-dependencies"),
        ("cooldown_until", "2026-08-15T00:00:00+00:00", "--cooldown-until"),
        ("effect_check", "confirmed", "effect_checkを除いて"),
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
    assert "うっかり防止" in err and "迂回せず" not in err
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


def test_terminal_state_edit_rejection_guides_to_accepted_return_form(tmp_path: pathlib.Path) -> None:
    with pytest.raises(_wi_web_input.WebInputError) as raised:
        mutation_content.edit_entry_content(
            tmp_path, state="adopted", filename="20260930-000000-001.md", content="本文", draft=None
        )

    next_action = raised.value.next_action
    assert "`atk wi return-to-inbox <ファイル名> --state <adopted|rejected>`" in next_action
    parser = atk._build_parser()
    parser.parse_args(["wi", "return-to-inbox", "20260930-000000-001.md", "--state", "adopted"])

    with pytest.raises(SystemExit):
        parser.parse_args(["wi", "return-to-inbox", "20260930-000000-001.md", "--state"])


def test_append_keeps_metadata_of_removed_features(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    record = "## 反映後の観測の再開記録\n\n- 残る条件: 配備先で確かめる\n\n<!-- atk:observation-record:end -->"
    path = _write_awi_file(notes, "fb-001.md", body=f"旧記録\n\n{record}\n\n## ユーザーコメント\n\nユーザーの記入")
    removed = "effect_check: pending\nobservation:\n  resume: observe\n  deadline: '2099-01-01T00:00+09:00'\n"
    path.write_text(path.read_text(encoding="utf-8").replace("type: awi\n", f"type: awi\n{removed}"), encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    monkeypatch.setenv("CLAUDECODE", "1")
    draft = tmp_path / "append.md"
    draft.write_text("新しい記録\n", encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "edit", path.name, "--append", "--body-file", str(draft)], home=tmp_path)
    assert result.value.code == 0
    saved = path.read_text(encoding="utf-8")
    assert removed in saved and "旧記録" in saved and record in saved and "新しい記録" in saved
    assert path.name in readiness.calculate_readiness(notes, None).ready, "期限が値にだけあるWIも候補に出る"
    assert saved.endswith("## ユーザーコメント\n\nユーザーの記入\n")


@pytest.mark.parametrize("key", [*entry_edit._RESERVED_EDIT_KEY_NEXT_ACTIONS, "priority", "kind", "question_type"])  # noqa: SLF001
def test_append_with_metadata_shows_how_to_set_each_key(
    key: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "fb-001.md")
    original = path.read_text(encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    def next_action(*extra: str) -> str:
        with pytest.raises(SystemExit) as result:
            atk.main([*_edit_body_args(tmp_path, path.name, f"---\n{key}: 値\n---\n\n追記の本文"), *extra], home=tmp_path)
        assert result.value.code == 1
        [action] = _next_action_lines(capsys.readouterr().err)
        return action

    appended = next_action("--append")
    assert path.read_text(encoding="utf-8") == original
    if (shared := entry_edit._RESERVED_EDIT_KEY_NEXT_ACTIONS.get(key)) is not None:  # noqa: SLF001
        assert shared in appended and shared in next_action()
    elif key == "question_type":
        assert "question_typeを除く" in appended and "変える" not in appended
    else:
        assert f"{key}を除き" in appended and "`--append`を付けない`atk wi edit <FILE> --body-file <原稿>`" in appended


def test_guided_command_adds_a_dependency_and_keeps_the_existing_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    old, new, name = (f"20260930-00000{index}-001.md" for index in range(3))
    for filename in (old, new, name):
        path = _write_awi_file(notes, filename)
    path.write_text(
        path.read_text(encoding="utf-8").replace("type: awi\n", f"type: awi\ndepends_on:\n- {old}\n"), encoding="utf-8"
    )
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    with pytest.raises(SystemExit):
        atk.main([*_edit_body_args(tmp_path, name, f"---\ndepends_on: [{new}]\n---\n\n追記"), "--append"], home=tmp_path)
    assert "`atk wi set-dependencies <FILE>`" in (err := capsys.readouterr().err) and "`--add <依存先>`" in err
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "set-dependencies", name, "--add", new], home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    saved = path.read_text(encoding="utf-8")
    assert old in saved and new in saved
