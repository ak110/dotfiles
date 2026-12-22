import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi
from agent_toolkit._atk.wi.mutations import content as mutation_content
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_bodies import UWI_DECISION_FIELDS
from agent_toolkit._testing.wi_entry_files import entry_path as _fixed_path
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args
from agent_toolkit._testing.wi_mutations_support import _write_uwi_entry
from agent_toolkit.atk_test import _make_subprocess_fake, _setup_notes, _write_awi_file


def test_edit_keeps_git_identity_diagnostic(tmp_path, monkeypatch, capsys):
    notes = git_repository.init_repository(_setup_notes(tmp_path), commit_message="notes")
    filename = "20261120-090000-001.md"
    path = _write_awi_file(notes, filename)
    git_repository.commit_all(notes, "original item")
    head = git_repository.git_output(notes, "rev-parse", "HEAD")
    monkeypatch.delenv("GIT_AUTHOR_NAME", raising=False)
    monkeypatch.delenv("GIT_COMMITTER_NAME", raising=False)
    git_repository.run_git(notes, "config", "user.name", "")
    identity = git_repository.run_git(notes, "var", "GIT_AUTHOR_IDENT", check=False)
    assert identity.returncode != 0
    args = [*_edit_body_args(tmp_path, filename, "# 編集後の本文"), "--target-repo", "github.com/example/foo"]

    with pytest.raises(SystemExit) as failure:
        atk.main(args, home=tmp_path)
    assert failure.value.code == 1
    output = capsys.readouterr()
    assert identity.stderr.strip() in output.err
    assert "成功:" not in output.out
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == head
    assert git_repository.git_output(notes, "diff", "--cached", "--name-only") == path.relative_to(notes).as_posix()


@pytest.mark.parametrize(
    ("state", "directive", "expected_branch"),
    [
        ("inbox", 'merge_branch: ""\n', None),
        ("processing", 'merge_branch: ""\n', None),
        ("adopted", 'merge_branch: ""\n', False),
        ("inbox", "", "existing"),
        ("inbox", "merge_branch: feature/new\n", "feature/new"),
        ("inbox", 'merge_branch: " "\n', False),
        ("inbox", "merge_branch: null\n", False),
        ("inbox", "merge_branch:\n", False),
        ("inbox", "merge_branch: bad branch\n", False),
    ],
)
def test_noninteractive_merge_awi_replacement(tmp_path, capsys, state, directive, expected_branch):
    notes = git_repository.init_repository(_setup_notes(tmp_path), commit_message="notes")
    filename = "20261120-090000-001.md"
    path = _write_awi_file(notes, filename)
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    current, body = parsed
    current["state"] = state
    if state == "processing":
        current["owner"] = {"id": "test-owner", "host": "test-host", "kind": "user"}
    keys = {"merge_branch": "existing", "merge_local_verification": "/old/record.json", "merge_ci_workflow": "Test"}
    original = frontmatter_parser.serialize_frontmatter({**current, **keys}, body)
    path.write_text(original, encoding="utf-8")
    git_repository.commit_all(notes, "merge request")
    message = f"---\n{directive}---\n# 差し替えた本文\n" if directive else "# 差し替えた本文\n"
    args = [*_edit_body_args(tmp_path, filename, message), "--target-repo", current["target_repo"]]

    for dry_run in (True, False):
        with pytest.raises(SystemExit) as result:
            atk.main([*args, *(["--dry-run"] if dry_run else [])], home=tmp_path)
        output = capsys.readouterr()
        expected_code = 2 if state == "adopted" else 1 if expected_branch is False else 0
        assert result.value.code == expected_code, output.err
        if expected_branch is None:
            message = "保存するとAWIのマージ指定が外れる" if dry_run else "AWIのマージ指定を解除した"
            assert message in output.out
        saved = path.read_text(encoding="utf-8")
        if dry_run or expected_branch is False:
            assert saved == original
    if expected_branch is not False:
        updated = frontmatter_parser.parse_frontmatter(saved)
        assert updated is not None
        data, body = updated
        assert body.strip() == "# 差し替えた本文"
        assert {key: value for key, value in data.items() if key not in keys} == current
        if expected_branch is None:
            assert not keys.keys() & data.keys()
        else:
            assert {key: data[key] for key in keys} == {**keys, "merge_branch": expected_branch}


class TestEditBodyFile:
    @pytest.mark.parametrize(
        ("source", "answer", "material", "accepted"),
        [
            ("agent", "", "", False),
            ("agent", "", "ユーザーにしか決められない点: 表示順\nエージェントが代われない理由: ", False),
            ("agent", "", UWI_DECISION_FIELDS, True),
            ("agent", "回答済み", "", True),
            ("", "", "", True),
        ],
    )
    def test_edit_decision_fields_require_only_unanswered_questions_with_source(
        self, tmp_path, monkeypatch, capsys, source, answer, material, accepted
    ):
        notes = _setup_notes(tmp_path)
        metadata = "target_repo: github.com/example/foo\ntype: uwi\nquestion_type: yes-no"
        if source:
            metadata += f"\nsource: {source}"
        path = _write_uwi_entry(notes, "uwi-001.md", frontmatter=metadata, answer=answer)
        original = path.read_text(encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        body = f"表示順は日付順でよいか？\n\n## 判断材料\n\n{material}"

        with pytest.raises(SystemExit) as result:
            atk.main(_edit_body_args(tmp_path, path.name, body), home=tmp_path)

        saved = path.read_text(encoding="utf-8")
        assert result.value.code == (0 if accepted else 1)
        if accepted:
            assert body.strip() in saved
            assert saved.split(uwi.ANSWER_MARKER)[1] == original.split(uwi.ANSWER_MARKER)[1]
        else:
            assert "エージェントが代われない理由:" in capsys.readouterr().err
            assert saved == original

    @pytest.mark.parametrize("question_type", ["choice", "post-approval"])
    def test_uwi_question_and_scope_update_preserves_answer(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        question_type: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_uwi_entry(
            notes,
            "uwi-001.md",
            frontmatter=("target_repo: github.com/example/foo\ntype: uwi\nscope: old\nquestion_type: choice\nchoices: A,B"),
        )
        original_answer = path.read_text(encoding="utf-8").split(uwi.ANSWER_HEADING, maxsplit=1)[1]
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        message = f"---\nscope: new\nquestion_type: {question_type}\n---\n\n変更後の質問"

        with pytest.raises(SystemExit) as exc_info:
            atk.main(_edit_body_args(tmp_path, "uwi-001.md", message), home=tmp_path)

        assert exc_info.value.code == 0
        content = path.read_text(encoding="utf-8")
        assert "scope: new" in content
        assert f"question_type: {question_type}" in content
        if question_type == "post-approval":
            assert "choices:" not in content
        assert "変更後の質問" in content
        assert content.split(uwi.ANSWER_HEADING, maxsplit=1)[1] == original_answer

    @pytest.mark.parametrize(
        ("message", "expected_code"),
        [
            ("---\nsubmitter_session: other-session\n---\n\n変更後の質問", 1),
            ("---\nsubmitter_session: self-session\n---\n\n変更後の質問", 0),
        ],
    )
    def test_uwi_edit_keeps_stored_submitter_session(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        message: str,
        expected_code: int,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_uwi_entry(
            notes,
            "uwi-001.md",
            frontmatter=(
                "target_repo: github.com/example/foo\ntype: uwi\nquestion_type: free-form\nsubmitter_session: self-session"
            ),
        )
        original = path.read_text(encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(_edit_body_args(tmp_path, "uwi-001.md", message), home=tmp_path)

        assert exc_info.value.code == expected_code
        if expected_code:
            assert "予約キー" in capsys.readouterr().err
            assert path.read_text(encoding="utf-8") == original
        else:
            saved = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
            assert saved is not None and saved[0]["submitter_session"] == "self-session"
            assert "変更後の質問" in saved[1]

    @pytest.mark.parametrize(
        "message",
        [
            f"変更後\n\n{uwi.ANSWER_HEADING}\n記入済みの回答\n",
            f"変更後\n\n{uwi.ANSWER_MARKER}\n",
            "---\nquestion_type: invalid\n---\n\n変更後",
            "---\nquestion_type: choice\nchoices:\n---\n\n変更後",
        ],
    )
    def test_uwi_rejects_invalid_question_message(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        message: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_uwi_entry(notes, "uwi-001.md")
        original = path.read_text(encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(_edit_body_args(tmp_path, "uwi-001.md", message), home=tmp_path)

        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "Traceback" not in captured.err
        assert path.read_text(encoding="utf-8") == original

    def test_uwi_uses_last_answer_marker_and_preserves_answer_region(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_uwi_entry(
            notes,
            "uwi-001.md",
            question=f"前半\n\n{uwi.ANSWER_MARKER}\n\n後半",
            answer="保持する回答",
        )
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(_edit_body_args(tmp_path, "uwi-001.md", "変更後の質問"), home=tmp_path)

        assert exc_info.value.code == 0
        content = path.read_text(encoding="utf-8")
        assert content.count(uwi.ANSWER_MARKER) == 1
        assert content.endswith(f"{uwi.ANSWER_MARKER}\n保持する回答\n")

    @pytest.mark.parametrize("operation", ["add", "change", "delete"])
    @pytest.mark.parametrize(
        ("key", "before", "after"),
        [
            ("target_commit", "a" * 40, "b" * 40),
            ("depends_on", ["before.md"], ["after.md"]),
            ("cooldown_until", "2026-09-01T00:00:00+00:00", "2026-09-02T00:00:00+00:00"),
            ("repair_target", "before.md", "after.md"),
            ("repair_kind", "before", "after"),
            ("plan_file", "/tmp/before.md", "/tmp/after.md"),
        ],
    )
    def test_edit_content_allows_reserved_frontmatter_mutations(
        self,
        operation: str,
        key: str,
        before: object,
        after: object,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "fb-001.md")
        parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        original_data, body = parsed
        if operation != "add":
            original_data[key] = before
        original = frontmatter_parser.serialize_frontmatter(original_data, body)
        path.write_text(original, encoding="utf-8")
        updated_data = dict(original_data)
        if operation == "delete":
            updated_data.pop(key)
        else:
            updated_data[key] = after
        updated = frontmatter_parser.serialize_frontmatter(updated_data, body)
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        assert mutation_content.edit_entry_content(
            notes,
            state="inbox",
            filename="fb-001.md",
            content=updated,
            storage=_wi_sync.Storage(lock_timeout=2.0),
        )

        saved = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert saved is not None
        assert saved[0] == updated_data

    def test_edit_content_boundary_invalidates_target_commit_on_target_repo_change(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "fb-001.md")
        original = path.read_text(encoding="utf-8").replace(
            "type: awi\n",
            f"type: awi\ntarget_commit: {'a' * 40}\n",
        )
        path.write_text(original, encoding="utf-8")
        updated = original.replace("target_repo: github.com/example/foo", "target_repo: github.com/example/new")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        assert mutation_content.edit_entry_content(
            notes,
            state="inbox",
            filename="fb-001.md",
            content=updated,
            storage=_wi_sync.Storage(lock_timeout=2.0),
        )

        parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        assert parsed[0]["target_repo"] == "github.com/example/new"
        assert "target_commit" not in parsed[0]

    def test_edit_preserves_plan_file_when_only_body_changes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "fb-001.md")
        original = path.read_text(encoding="utf-8").replace(
            "type: awi\n",
            "type: awi\nplan_file: /tmp/plan.md\n",
        )
        path.write_text(original, encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(_edit_body_args(tmp_path, "fb-001.md", "編集後"), home=tmp_path)

        assert exc_info.value.code == 0
        parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        assert parsed[0]["plan_file"] == "/tmp/plan.md"

    def test_edit_raises_web_input_error_when_frontmatter_is_corrupt(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _fixed_path(notes, "fb-001.md")
        path.write_text("---\ntarget_repo: [broken\n---\n本文\n", encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(_edit_body_args(tmp_path, "fb-001.md", "編集後"), home=tmp_path)

        assert exc_info.value.code == 1
        assert "frontmatterのstateが不正または欠落" in capsys.readouterr().err


@pytest.mark.parametrize("entry_type", ["awi", "uwi"])
@pytest.mark.parametrize("operation", ["same", "omit", "change", "new"])
@pytest.mark.parametrize(
    "key,value",
    [
        ("target_commit", "a" * 40),
        ("depends_on", ["dependency.md"]),
        ("cooldown_until", "2026-10-20T00:00:00+09:00"),
        ("repair_target", "repair.md"),
        ("repair_kind", "input"),
        ("plan_file", "/plans/example.md"),
        ("submitter_session", "session-1"),
    ],
)
def test_edit_reserved_metadata_roundtrip(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entry_type: str,
    operation: str,
    key: str,
    value: object,
) -> None:
    notes = _setup_notes(tmp_path)
    filename = "fb-001.md"
    path = _write_awi_file(notes, filename) if entry_type == "awi" else _write_uwi_entry(notes, filename)
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    data, body = parsed
    if operation != "new":
        data[key] = value
    original = frontmatter_parser.serialize_frontmatter(data, body)
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    updates = {} if operation == "omit" else {key: "changed" if operation == "change" else value}
    message = frontmatter_parser.serialize_frontmatter(updates, "編集後の本文")
    args = _edit_body_args(tmp_path, filename, message)
    for dry_run in (True, False):
        with pytest.raises(SystemExit) as result:
            atk.main([*args, *(["--dry-run"] if dry_run else [])], home=tmp_path)
        output = capsys.readouterr()
        accepted = operation in ("same", "omit")
        assert result.value.code == (0 if accepted else 1), output.err
        saved = path.read_text(encoding="utf-8")
        if not accepted or dry_run:
            assert saved == original
        else:
            updated = frontmatter_parser.parse_frontmatter(saved)
            assert updated is not None and updated[0][key] == value
            assert "編集後の本文" in saved
            if entry_type == "uwi":
                assert "既存回答" in saved
        if not accepted:
            assert key in output.err and "次の操作:" in output.err


@pytest.mark.parametrize("change_repo", [False, True])
def test_show_body_edit_keeps_or_invalidates_target_commit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change_repo: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    filename = "fb-001.md"
    path = _write_awi_file(notes, filename, body="変更前")
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    data, body = parsed
    data["target_commit"] = "a" * 40
    path.write_text(frontmatter_parser.serialize_frontmatter(data, body), encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    with pytest.raises(SystemExit) as shown:
        atk.main(["wi", "show", filename, "--skip-pull"], home=tmp_path)
    assert shown.value.code == 0
    message = capsys.readouterr().out.split("\n", 2)[2].replace("変更前", "変更後")
    if change_repo:
        message = message.replace("github.com/example/foo", "github.com/example/bar")
    args = _edit_body_args(tmp_path, filename, message)
    for dry_run in (True, False):
        with pytest.raises(SystemExit) as result:
            atk.main([*args, *(["--dry-run"] if dry_run else [])], home=tmp_path)
        assert result.value.code == 0, capsys.readouterr().err
    saved = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert saved is not None and "変更後" in saved[1]
    assert saved[0].get("target_commit") == (None if change_repo else "a" * 40)


@pytest.mark.parametrize(
    ("stored", "requested", "expected"),
    [
        ("", "priority: high", "high"),
        ("priority: high\n", "source: agent", "high"),
        ("priority: high\n", "priority: normal", None),
        ("when_idle: true\n", "source: agent", "low"),
        ("priority: low\n", "when_idle: false", None),
        ("", "priority: urgent", "error"),
    ],
)
def test_edit_changes_or_keeps_the_priority(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], stored: str, requested: str, expected: str | None
) -> None:
    notes = git_repository.init_repository(_setup_notes(tmp_path), commit_message="notes")
    filename = "20261218-170000-001.md"
    path = _write_awi_file(notes, filename)
    original = path.read_text(encoding="utf-8").replace("type: awi\n", f"type: awi\n{stored}")
    path.write_text(original, encoding="utf-8")
    git_repository.commit_all(notes, "original item")
    message = f"---\n{requested}\n---\n# 元の項目\n"
    args = [*_edit_body_args(tmp_path, filename, message), "--target-repo", "github.com/example/foo"]
    with pytest.raises(SystemExit) as result:
        atk.main(args, home=tmp_path)
    assert result.value.code == (1 if expected == "error" else 0), capsys.readouterr().err
    saved = path.read_text(encoding="utf-8")
    if expected == "error":
        assert saved == original
        return
    assert "when_idle" not in saved
    assert [line for line in saved.splitlines() if line.startswith("priority:")] == (
        [] if expected is None else [f"priority: {expected}"]
    )
