import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import batch as wi_batch
from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._atk.wi import user_comment
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._atk.wi.mutations import content as mutation_content
from agent_toolkit._atk.wi.mutations import dependencies as mutation_dependencies
from agent_toolkit._atk.wi.mutations import transitions as mutation_transitions
from agent_toolkit._common.quotation_heading import FORMER_QUOTATION_HEADING, QUOTATION_HEADING
from agent_toolkit._common.rejection import Check
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY
from agent_toolkit._testing.wi_entry_files import entry_path as _fixed_path
from agent_toolkit._testing.wi_mutations_content_support import _USER_COMMENT_ERROR, _edit_body_args
from agent_toolkit._testing.wi_mutations_support import (
    _disable_convert_git,
    _disable_transition_git,
    _write_convert_awi,
    _write_uwi_entry,
)
from agent_toolkit.atk_test import _FIXED_DT, _GitCall, _make_subprocess_fake, _setup_notes, _write_awi_file


@pytest.mark.parametrize(
    "operation",
    ["hold", "unhold", "start-processing", "dependencies", "cooldown", "target-repo", "batch", "result"],
)
def test_public_append_survives_following_updates(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "record.md", body="元の要求")
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    with pytest.raises(SystemExit) as appended:
        atk.main(_edit_body_args(tmp_path, path.name, "再開に必要な記録", append=True), home=tmp_path)
    assert appended.value.code == 0
    original = path.read_text(encoding="utf-8")
    parsed = frontmatter_parser.parse_frontmatter(original)
    assert parsed is not None
    original_body = parsed[1]
    if operation in {"hold", "unhold", "start-processing"}:
        if operation == "unhold":
            with pytest.raises(SystemExit) as held:
                atk.main(["wi", "hold", path.name, "--user-instruction"], home=tmp_path)
            assert held.value.code == 0
        instruction = ["--user-instruction"] if operation in {"hold", "unhold"} else []
        with pytest.raises(SystemExit) as changed:
            atk.main(["wi", operation, path.name, *instruction], home=tmp_path)
        assert changed.value.code == 0
    elif operation == "dependencies":
        _write_awi_file(notes, "dependency.md")
        mutation_dependencies.set_entry_dependencies(notes, filename=path.name, depends_on=("dependency.md",))
    elif operation == "cooldown":
        with pytest.raises(SystemExit) as changed:
            atk.main(
                [
                    "wi",
                    "edit",
                    path.name,
                    "--cooldown-until",
                    "2999-01-01T00:00:00+00:00",
                    "--cooldown-reason",
                    "上流の公開待ち",
                ],
                home=tmp_path,
            )
        assert changed.value.code == 0
    elif operation == "target-repo":
        body_file = tmp_path / "repo.md"
        body_file.write_text(original.replace("github.com/example/foo", "github.com/example/bar"), encoding="utf-8")
        with pytest.raises(SystemExit) as changed:
            atk.main(["wi", "edit", path.name, "--body-file", str(body_file)], home=tmp_path)
        assert changed.value.code == 0
    elif operation == "batch":
        destination = tmp_path / "imported"
        destination.mkdir()
        original = original.rstrip("\n") + "\n"
        wi_batch.add_batch_entries(destination, texts=[f"### {path.name} [inbox]\n{original}"], now=_FIXED_DT)
        notes = destination
        path = wi_entries.entry_path(notes, path.name)
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    else:
        with pytest.raises(SystemExit) as changed:
            atk.main(["wi", "adopt", path.name, "--note", "終了結果"], home=tmp_path)
        assert changed.value.code == 0
    saved = path.read_text(encoding="utf-8")
    assert original_body in saved
    metadata = frontmatter_parser.parse_frontmatter(saved)
    assert metadata is not None
    if operation in {"hold", "unhold", "start-processing", "result"}:
        expected_state = {
            "hold": "hold",
            "unhold": "inbox",
            "start-processing": "processing",
            "result": "adopted",
        }[operation]
        assert metadata[0]["state"] == expected_state
    elif operation == "dependencies":
        assert metadata[0]["depends_on"] == ["dependency.md"]
    elif operation == "cooldown":
        assert metadata[0]["cooldown_until"] == "2999-01-01T00:00:00+00:00"
    elif operation == "target-repo":
        assert metadata[0]["target_repo"] == "github.com/example/bar"
    elif operation == "batch":
        assert saved == original
    capsys.readouterr()
    with pytest.raises(SystemExit) as shown:
        atk.main(["wi", "show", path.name, "--skip-pull"], home=tmp_path)
    assert shown.value.code == 0
    assert "再開に必要な記録" in capsys.readouterr().out


def test_record_preservation_assertion_detects_dependency_body_loss(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    update = mutation_dependencies.set_entry_dependencies

    def lose_record(notes: pathlib.Path, **kwargs: Any) -> object:
        result = update(notes, **kwargs)
        path = _fixed_path(notes, str(kwargs["filename"]))
        text = path.read_text(encoding="utf-8")
        path.write_text(text.partition("\n## 処理結果\n")[0] + "\n", encoding="utf-8")
        return result

    monkeypatch.setattr(mutation_dependencies, "set_entry_dependencies", lose_record)
    with pytest.raises(AssertionError):
        test_public_append_survives_following_updates(tmp_path, monkeypatch, capsys, "dependencies")


@pytest.mark.parametrize("dry_run", [False, True])
def test_edit_accepts_colloquial_and_dash_without_warnings(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "entry.md", body=AGENT_AWI_BODY, source="test")
    original = path.read_bytes()
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    body = AGENT_AWI_BODY + "\n説明\u2014補足。すぐ\u6765\u3044。\n"
    args = _edit_body_args(tmp_path, "entry.md", "---\ntitle: 原稿\n---\n" + body)
    with pytest.raises(SystemExit) as result:
        atk.main([*args, "--dry-run"] if dry_run else args, home=tmp_path)
    assert result.value.code == 0
    assert not capsys.readouterr().err
    if dry_run:
        assert path.read_bytes() == original
    else:
        assert body in path.read_text(encoding="utf-8")


def test_hold_and_unhold_reuse_standard_transition(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "entry.md")
    _disable_transition_git(monkeypatch)

    mutation_transitions.transition_entries(notes, action="hold", filenames=["entry.md"], now=_FIXED_DT)
    assert "state: hold\n" in _fixed_path(notes, "entry.md").read_text(encoding="utf-8")

    mutation_transitions.transition_entries(notes, action="unhold", filenames=["entry.md"], now=_FIXED_DT)
    assert "state: inbox\n" in _fixed_path(notes, "entry.md").read_text(encoding="utf-8")


def test_return_rejected_entry_to_inbox_strips_terminal_result(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "entry.md")
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="reject", filenames=["entry.md"], now=_FIXED_DT)
    rejected = _fixed_path(notes, "entry.md")
    assert "## 処理結果" in rejected.read_text(encoding="utf-8")

    mutation_transitions.transition_entries(
        notes,
        action="return-to-inbox",
        filenames=["entry.md"],
        state="rejected",
        now=_FIXED_DT,
    )

    returned = _fixed_path(notes, "entry.md")
    assert returned.is_file()
    assert "## 処理結果" not in returned.read_text(encoding="utf-8")


def test_remove_targets_explicit_and_stored_state(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _disable_transition_git(monkeypatch)
    content = "---\nstate: inbox\ntarget_repo: github.com/example/foo\ntype: awi\n---\n\n本文\n"
    inbox = _fixed_path(notes, "inbox.md")
    processing = _fixed_path(notes, "processing.md")
    inbox.write_text(content, encoding="utf-8")
    processing_content = content.replace("state: inbox", "state: processing")
    processing.write_text(processing_content, encoding="utf-8")

    removed = mutation_transitions.transition_entries(
        notes,
        action="remove",
        filenames=[inbox.name],
        now=_FIXED_DT,
        state="inbox",
        expected_content=content,
    )
    assert removed == [inbox.name]
    assert not inbox.exists()
    assert processing.read_text(encoding="utf-8") == processing_content

    inbox.write_text(content, encoding="utf-8")
    removed = mutation_transitions.transition_entries(
        notes,
        action="remove",
        filenames=[processing.name],
        now=_FIXED_DT,
        force=True,
    )
    assert removed == [processing.name]
    assert inbox.exists()
    assert not processing.exists()


def test_set_dependencies_can_clear_dependencies(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_convert_awi(notes, "awi.md")
    text = path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [old.md]\n")
    path.write_text(text, encoding="utf-8")
    _disable_convert_git(monkeypatch)

    mutation_dependencies.set_entry_dependencies(notes, filename="awi.md", depends_on=())

    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert "depends_on" not in parsed[0]


def test_return_to_inbox_moves_processing_to_inbox(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "entry.md")
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["entry.md"], now=_FIXED_DT)
    filenames = mutation_transitions.transition_entries(
        notes,
        action="return-to-inbox",
        filenames=["entry.md"],
        now=_FIXED_DT,
    )
    assert filenames == ["entry.md"]
    assert "state: inbox\n" in _fixed_path(notes, "entry.md").read_text(encoding="utf-8")


def test_cooldown_return_rejects_uwi_mixture_without_changes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "awi.md")
    _write_uwi_entry(notes, "uwi.md")
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["awi.md", "uwi.md"], now=_FIXED_DT)
    awi = _fixed_path(notes, "awi.md")
    uwi_path = _fixed_path(notes, "uwi.md")
    original_awi = awi.read_text(encoding="utf-8")
    original_uwi = uwi_path.read_text(encoding="utf-8")

    with pytest.raises(_wi_web_input.WebInputError, match="AWI専用"):
        mutation_transitions.transition_entries(
            notes,
            action="return-to-inbox",
            filenames=["awi.md", "uwi.md"],
            now=_FIXED_DT,
            cooldown=mutation_transitions.Cooldown("2999-01-01T00:00:00+00:00", "公開予定日が告知されている"),
        )

    assert awi.read_text(encoding="utf-8") == original_awi
    assert uwi_path.read_text(encoding="utf-8") == original_uwi


class TestRejectDeletes:
    def test_single_file_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "reject", "fb-001.md"], home=tmp_path)

        assert exc_info.value.code == 0
        assert "state: rejected\n" in _fixed_path(notes, "fb-001.md").read_text(encoding="utf-8")
        commit_cmd = [c["cmd"] for c in git_calls if "commit" in c["cmd"]][0]
        assert "chore: process 1 entry (rejected)" in commit_cmd


class TestRejectZeroArgs:
    def test_no_args_exits(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        _setup_notes(tmp_path)
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "reject"], home=tmp_path)

        assert exc_info.value.code == 2


class TestRmMultiple:
    @pytest.mark.usefixtures("leaf_git_commands")
    @pytest.mark.cpu_limit(
        1.0,
        reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.383秒。"),
    )
    @pytest.mark.parametrize("entry_type", ["awi", "uwi"])
    def test_multiple_files_removed_single_commit(
        self,
        tmp_path: pathlib.Path,
        entry_type: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        filenames = ["fb-001.md", "fb-002.md"]
        write_entry = _write_awi_file if entry_type == "awi" else _write_uwi_entry
        removed = [write_entry(notes, filename) for filename in filenames]
        untouched = write_entry(notes, "untouched.md")
        preserved = untouched.read_bytes()
        git_repository.init_repository(notes, commit_message="before removal")
        before = git_repository.git_output(notes, "rev-parse", "HEAD")
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", "rm", *filenames, "--target-repo=github.com/example/foo"], home=tmp_path)
        assert result.value.code == 0
        assert all(not path.exists() for path in removed)
        assert untouched.read_bytes() == preserved
        assert git_repository.git_output(notes, "rev-list", "--count", f"{before}..HEAD") == "1"
        assert git_repository.git_output(notes, "diff", "--name-status", before, "HEAD").splitlines() == [
            f"D\t{path.relative_to(notes).as_posix()}" for path in removed
        ]
        assert git_repository.git_output(notes, "status", "--porcelain") == ""


def test_agent_environment_allows_comment_neutral_edit_and_append(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    edit_path = _write_awi_file(notes, "edit.md", body=AGENT_AWI_BODY, source="test")
    append_path = _write_awi_file(notes, "append.md", body="追記前")
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as edit_exit:
        atk.main(_edit_body_args(tmp_path, "edit.md", AGENT_AWI_BODY + "\n編集後"), home=tmp_path)
    with pytest.raises(SystemExit) as append_exit:
        atk.main(_edit_body_args(tmp_path, "append.md", "追記後", append=True), home=tmp_path)

    assert edit_exit.value.code == 0
    assert append_exit.value.code == 0
    assert edit_path.read_text(encoding="utf-8").endswith("編集後\n")
    assert append_path.read_text(encoding="utf-8").endswith("追記前\n\n\n## 処理結果\n\n追記後")


@pytest.mark.parametrize("source", [None, "test"])
def test_agent_environment_edit_preserves_saved_user_comment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    source: str | None,
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(
        notes,
        "fb.md",
        body="編集前\n\n## ユーザーコメント\n\n保持する",
        source=source,
    )
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    updated = "編集後" if source is None else AGENT_AWI_BODY + "\n編集後"
    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb.md", updated), home=tmp_path)

    assert exc_info.value.code == 0
    assert path.read_text(encoding="utf-8").endswith("編集後\n\n## ユーザーコメント\n\n保持する\n")


def test_agent_environment_append_inserts_before_user_comment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "fb.md", body="追記前\n\n## ユーザーコメント\n\n保持する")
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb.md", "追記後", append=True), home=tmp_path)

    assert exc_info.value.code == 0
    text = path.read_text(encoding="utf-8")
    assert text.index("追記前") < text.index("## 処理結果") < text.index("追記後") < text.index("## ユーザーコメント")
    assert text.endswith("## ユーザーコメント\n\n保持する\n")


@pytest.mark.parametrize(
    ("body", "message", "result_count"),
    [
        ("追記前", "追記後", 1),
        ("追記前\n\n## 処理結果\n\n既存メモ", "追記後", 1),
        ("追記前", "## 処理結果\n\n追記後", 1),
    ],
)
def test_agent_append_adds_one_result_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    body: str,
    message: str,
    result_count: int,
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "fb.md", body=body)
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb.md", message, append=True), home=tmp_path)

    assert exc_info.value.code == 0
    text = path.read_text(encoding="utf-8")
    assert text.count("## 処理結果") == result_count
    assert text.index(message.splitlines()[-1]) > text.index("## 処理結果")


def test_agent_append_preserves_original_and_user_comment_bytes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "fb.md", body="原本文\n\n```text\n添付ログ\n```\n\n## ユーザーコメント\n\n要求")
    original = path.read_bytes()
    comment = "## ユーザーコメント\n\n要求\n".encode()
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb.md", "処理メモ", append=True), home=tmp_path)

    assert exc_info.value.code == 0
    saved = path.read_bytes()
    assert original.removesuffix(comment) in saved
    assert saved.endswith(comment)


def test_human_append_inserts_before_first_result_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "fb.md", body="元の要求\n\n## 処理結果\n\n処理メモ")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb.md", "追加要求", append=True), home=tmp_path)

    assert exc_info.value.code == 0
    text = path.read_text(encoding="utf-8")
    assert text.index("元の要求") < text.index("追加要求") < text.index("## 処理結果")


@pytest.mark.parametrize("result", ["", "## 処理結果\n\n処理メモ\n\n"])
def test_human_append_keeps_user_comment_last_for_later_agent_edits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    result: str,
) -> None:
    notes = _setup_notes(tmp_path)
    comment = "## ユーザーコメント\n\n要求"
    path = _write_awi_file(notes, "fb.md", body=f"元の要求\n\n{result}{comment}")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as human:
        atk.main(_edit_body_args(tmp_path, "fb.md", "## 追記: 主題\n\n追加要求", append=True), home=tmp_path)
    assert human.value.code == 0
    text = path.read_text(encoding="utf-8")
    assert text.index("元の要求") < text.index("## 追記: 主題") < text.index("## 処理結果" if result else comment)
    assert text.endswith(f"\n\n{comment}\n")

    monkeypatch.setenv("AI_AGENT", "1")
    for message, append in (("エージェントの追記", True), ("置き換えた本文", False)):
        with pytest.raises(SystemExit) as agent:
            atk.main(_edit_body_args(tmp_path, "fb.md", message, append=append), home=tmp_path)
        assert agent.value.code == 0
        text = path.read_text(encoding="utf-8")
        assert message in text
        assert text.endswith(f"\n\n{comment}\n")


@pytest.mark.parametrize("append", [False, True], ids=["replace", "append"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["save", "dry-run"])
def test_agent_draft_that_hides_the_user_comment_is_rejected_until_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    append: bool,
    dry_run: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "fb.md", body=f"{AGENT_AWI_BODY}\n\n## ユーザーコメント\n\n要求", source="test")
    before = path.read_bytes()
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    opening = "```text\nログ"
    draft = opening if append else f"{AGENT_AWI_BODY}\n\n{opening}"
    options = ["--dry-run"] if dry_run else []

    with pytest.raises(SystemExit) as rejected:
        atk.main([*_edit_body_args(tmp_path, "fb.md", draft, append=append), *options], home=tmp_path)
    assert rejected.value.code == 1
    assert "ユーザーコメントが読めなくなる" in capsys.readouterr().err
    assert path.read_bytes() == before

    with pytest.raises(SystemExit) as accepted:
        atk.main([*_edit_body_args(tmp_path, "fb.md", draft + "\n```", append=append), *options], home=tmp_path)
    assert accepted.value.code == 0
    assert user_comment.extract_user_comment(path.read_text(encoding="utf-8")) == "要求"


def test_agent_environment_rejects_malformed_user_comment_structure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")

    assert mutation_content._reject_agent_user_comment_change(
        "本文\n",
        "本文\n\n## ユーザーコメント\n\n1\n\n## ユーザーコメント\n\n2\n",
    )
    failure, guidance, next_action = capsys.readouterr().err.splitlines()
    assert guidance == Check.AUTHORITY
    assert failure == _USER_COMMENT_ERROR

    assert next_action.startswith("次の操作: ")
    assert "ユーザーコメント節" in next_action
    assert "除いて再実行する" in next_action


@pytest.mark.parametrize("agent", [True, False])
@pytest.mark.parametrize("heading", ["完成条件", QUOTATION_HEADING, FORMER_QUOTATION_HEADING])
def test_append_accepts_heading_of_existing_section(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, agent: bool, heading: str
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "fb.md", body=f"# 題名\n\n## {QUOTATION_HEADING}\n\n> 元の発言\n\n## 完成条件\n\n1. 元の条件")
    if agent:
        monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb.md", f"## {heading}\n\n追記した行", append=True), home=tmp_path)

    assert exc_info.value.code == 0
    text = path.read_text(encoding="utf-8")
    assert "1. 元の条件" in text and text.endswith(f"## {heading}\n\n追記した行")
