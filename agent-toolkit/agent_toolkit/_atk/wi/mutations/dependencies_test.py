import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.environment import AGENT_ENVIRONMENT_VARIABLES
from agent_toolkit._atk.wi import add as wi_add
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._atk.wi import user_comment
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._atk.wi.mutations import content as mutation_content
from agent_toolkit._atk.wi.mutations import dependencies as mutation_dependencies
from agent_toolkit._atk.wi.mutations import transitions as mutation_transitions
from agent_toolkit._common.rejection import Check
from agent_toolkit._testing.agent_environment import clear_agent_environment
from agent_toolkit._testing.wi_mutations_support import (
    _disable_convert_git,
    _disable_transition_git,
    _write_convert_awi,
    _write_uwi_entry,
)
from agent_toolkit.atk_test import (
    _FIXED_DT,
    _GitCall,
    _make_subprocess_fake,
    _setup_notes,
    _write_awi_file,
)

_USER_COMMENT_ERROR = "失敗: " + user_comment.AGENT_USER_COMMENT_EDIT_ERROR


def test_hold_entries_accept_processing_terminal_removal_and_content_operations(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    filenames = ["process.md", "adopt.md", "reject.md", "remove.md", "edit.md", "append.md"]
    for filename in filenames:
        _write_awi_file(notes, filename)
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="hold", filenames=filenames, now=_FIXED_DT)

    mutation_transitions.transition_entries(
        notes, action="start-processing", filenames=["process.md"], state="hold", now=_FIXED_DT
    )
    mutation_transitions.transition_entries(notes, action="adopt", filenames=["adopt.md"], state="hold", now=_FIXED_DT)
    mutation_transitions.transition_entries(notes, action="reject", filenames=["reject.md"], state="hold", now=_FIXED_DT)
    mutation_transitions.transition_entries(notes, action="remove", filenames=["remove.md"], state="hold", now=_FIXED_DT)

    edit_path = notes / "2026/10/edit.md"
    append_path = notes / "2026/10/append.md"
    untouched = notes / "2026/10/adopt.md"
    preserved = untouched.read_bytes()
    edit_before = edit_path.read_text(encoding="utf-8")
    append_before = append_path.read_bytes()
    edited = edit_before.replace("本文", "編集後")
    appended = append_before + "\n追記\n".encode()
    assert mutation_content.edit_entry_content(notes, state="hold", filename="edit.md", content=edited, draft=None)
    assert mutation_content.append_entry_content(notes, state="hold", filename="append.md", content=appended, draft=None)

    assert "state: processing\n" in (notes / "2026/10/process.md").read_text(encoding="utf-8")
    assert "state: adopted\n" in untouched.read_text(encoding="utf-8")
    assert "state: rejected\n" in (notes / "2026/10/reject.md").read_text(encoding="utf-8")
    assert not (notes / "2026/10/remove.md").exists()
    assert edit_path.read_text(encoding="utf-8") == edited
    assert append_path.read_bytes() == appended
    assert "state: hold\n" in edited
    assert b"state: hold\n" in appended
    assert untouched.read_bytes() == preserved


@pytest.mark.parametrize(
    ("existing", "filename", "dependencies"),
    [
        (("first.md", "second.md"), "second.md", ("first.md",)),
        (("first.md", "second.md", "third.md"), "third.md", ("first.md",)),
    ],
)
def test_set_dependencies_rejects_mutual_and_existing_chain_cycles(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: tuple[str, ...],
    filename: str,
    dependencies: tuple[str, ...],
) -> None:
    notes = _setup_notes(tmp_path)
    for name in existing:
        path = _write_convert_awi(notes, name)
        if name == "first.md":
            path.write_text(
                path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [second.md]\n"),
                encoding="utf-8",
            )
        elif name == "second.md" and len(existing) == 3:
            path.write_text(
                path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [third.md]\n"),
                encoding="utf-8",
            )
    _disable_convert_git(monkeypatch)

    with pytest.raises(_wi_web_input.WebInputError, match="循環"):
        mutation_dependencies.set_entry_dependencies(notes, filename=filename, depends_on=dependencies)


def test_set_dependencies_updates_held_entry_and_keeps_hold_state(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    held = _write_convert_awi(notes, "held.md", state="hold")
    _write_convert_awi(notes, "first.md")
    _disable_convert_git(monkeypatch)

    mutation_dependencies.set_entry_dependencies(notes, filename="held.md", depends_on=("first.md",))

    assert held.exists()
    parsed = frontmatter_parser.parse_frontmatter(held.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["state"] == "hold"
    assert parsed[0]["depends_on"] == ["first.md"]


def test_set_dependencies_detects_cycle_through_held_entry(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    held = _write_convert_awi(notes, "held.md", state="hold")
    held.write_text(
        held.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [first.md]\n"),
        encoding="utf-8",
    )
    _write_convert_awi(notes, "first.md")
    _disable_convert_git(monkeypatch)

    with pytest.raises(_wi_web_input.WebInputError, match="循環"):
        mutation_dependencies.set_entry_dependencies(notes, filename="first.md", depends_on=("held.md",))


def _write_dependencies(notes: pathlib.Path, name: str, line: str) -> pathlib.Path:
    path = _write_convert_awi(notes, name)
    path.write_text(path.read_text(encoding="utf-8").replace("type: awi\n", f"type: awi\n{line}\n"), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("option", "expected"), [(["--depends-on", "first.md"], ["first.md"]), (["--add", "first.md"], ["first.md"]), ([], [])]
)
def test_set_dependencies_replaces_its_own_broken_value(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    option: list[str],
    expected: list[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _write_convert_awi(notes, "first.md")
    broken = _write_dependencies(notes, "broken.md", "depends_on: first.md")
    _disable_convert_git(monkeypatch)

    with pytest.raises(SystemExit, match="0"):
        atk.main(
            [
                "wi",
                "set-dependencies",
                "broken.md",
                *option,
                "--target-repo=github.com/example/foo",
            ],
            home=tmp_path,
        )

    parsed = frontmatter_parser.parse_frontmatter(broken.read_text(encoding="utf-8"))
    assert parsed is not None and parsed[0].get("depends_on", []) == expected
    assert "警告: " not in capsys.readouterr().err


@pytest.mark.parametrize("line", ["depends_on: first.md", "depends_on: [../outside.md]"])
def test_broken_entry_does_not_block_other_dependencies(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    notes = _setup_notes(tmp_path)
    broken = _write_dependencies(notes, "broken.md", line)
    before = broken.read_bytes()
    _write_dependencies(notes, "first.md", "depends_on: [second.md]")
    for name in ("second.md", "other.md"):
        _write_convert_awi(notes, name)
    _disable_convert_git(monkeypatch)

    mutation_dependencies.set_entry_dependencies(notes, filename="other.md", depends_on=("first.md",))
    warning = capsys.readouterr().err
    with pytest.raises(_wi_web_input.WebInputError, match="循環"):
        mutation_dependencies.set_entry_dependencies(notes, filename="second.md", depends_on=("first.md",))

    if line == "depends_on: first.md":
        assert "broken.md" in warning and "`atk wi set-dependencies broken.md --depends-on" in warning
    assert broken.read_bytes() == before


def test_unreadable_entry_is_named_while_other_dependencies_are_updated(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    broken, first, other = (f"20261001-000000-00{number}.md" for number in range(3))
    path = _write_dependencies(notes, broken, f"depends_on: [{first}")
    for name in (first, other):
        _write_convert_awi(notes, name)
    _disable_convert_git(monkeypatch)

    details = mutation_dependencies.set_entry_dependencies(notes, filename=other, depends_on=(first,))

    assert details["depends_on"] == [first]
    warning = capsys.readouterr().err
    assert f"更新した: {broken}" in warning and f"`{path}`" in warning and "`atk wi commit`" in warning


def test_cooldown_return_rejects_uwi_without_frontmatter_changes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _write_uwi_entry(notes, "uwi.md")
    _disable_transition_git(monkeypatch)
    mutation_transitions.transition_entries(notes, action="start-processing", filenames=["uwi.md"], now=_FIXED_DT)
    path = notes / "2026/10/uwi.md"
    original = path.read_text(encoding="utf-8")

    with pytest.raises(_wi_web_input.WebInputError, match="AWI専用"):
        mutation_transitions.transition_entries(
            notes,
            action="return-to-inbox",
            filenames=["uwi.md"],
            now=_FIXED_DT,
            cooldown=mutation_transitions.Cooldown("2999-01-01T00:00:00+00:00", "公開予定日が告知されている"),
        )

    assert path.read_text(encoding="utf-8") == original
    assert "state: processing\n" in original


class TestAdoptStampWithNote:
    def test_stamp_written_with_all_fields(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="元本文")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "adopt", "fb-001.md", "--note", "採用理由サマリー"],
                home=tmp_path,
            )

        assert exc_info.value.code == 0
        adopted_text = (notes / "2026" / "10" / "fb-001.md").read_text(encoding="utf-8")
        assert "## 処理結果" in adopted_text
        assert "- 採否: adopted" in adopted_text
        assert "- 処理日時: " in adopted_text
        assert "- メモ: 採用理由サマリー" in adopted_text


class TestRejectMultiple:
    def test_multiple_files_rejected_single_commit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        _write_awi_file(notes, "fb-002.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "reject", "fb-001.md", "fb-002.md"], home=tmp_path)

        assert exc_info.value.code == 0
        for filename in ("fb-001.md", "fb-002.md"):
            assert "state: rejected\n" in (notes / "2026" / "10" / filename).read_text(encoding="utf-8")
        commit_cmds = [c["cmd"] for c in git_calls if "commit" in c["cmd"]]
        assert len(commit_cmds) == 1
        assert "chore: process 2 entries (rejected)" in commit_cmds[0]


@pytest.mark.parametrize("environment_name", AGENT_ENVIRONMENT_VARIABLES)
@pytest.mark.parametrize("route", ("message", "editor", "append"))
def test_agent_environment_rejects_user_comment_change_in_each_cli_route(
    route: str,
    environment_name: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    filename = "20260827-000000-001.md"
    path = _write_awi_file(notes, filename, body="本文\n\n## ユーザーコメント\n\n保持する")
    original = path.read_bytes()
    body_file = tmp_path / "body.md"
    body_file.write_text("変更後\n\n## ユーザーコメント\n\n変更する", encoding="utf-8")
    clear_agent_environment(monkeypatch)
    monkeypatch.setenv(environment_name, "1")

    argv = ["wi", "edit", filename, "--body-file", str(body_file)]
    if route == "editor":
        monkeypatch.setenv("EDITOR", "fake-editor")

        def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
            if cmd[0] == "fake-editor":
                editor_path = pathlib.Path(cmd[1])
                editor_path.write_text(
                    editor_path.read_text(encoding="utf-8").replace("保持する", "変更する"),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(cmd, returncode=0)
            return _make_subprocess_fake([])(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake_run)
        argv = ["wi", "edit", filename]
    else:
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    if route == "append":
        argv = ["wi", "edit", "--append", filename, "--body-file", str(body_file)]
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path)

    assert exc_info.value.code == 1
    assert path.read_bytes() == original
    failure, guidance, next_action, *_kept_draft = capsys.readouterr().err.splitlines()
    assert guidance == Check.AUTHORITY
    assert failure == _USER_COMMENT_ERROR

    assert next_action.startswith("次の操作: ")
    assert "ユーザーコメント節" in next_action
    assert "除いて再実行する" in next_action


def test_agent_environment_rejects_add_with_user_comment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    body_file = tmp_path / "body.md"
    body_file.write_text("本文\n\n## ユーザーコメント\n\n移管するコメント", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            [
                "wi",
                "add",
                "--target-repo",
                "github.com/example/foo",
                "--body-file",
                str(body_file),
            ],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 1
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("route", ("message", "editor", "append"))
def test_cli_edit_omits_body_verification_details_for_each_write_route(
    route: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    filename = "20260827-000000-001.md"
    _write_awi_file(notes, filename, body="編集前")
    message = '編集後。"引用"を含む。\n\n## 見出し\n\n複数行。'
    body_file = tmp_path / "body.md"
    body_file.write_text(message, encoding="utf-8")
    argv = ["wi", "edit", filename, "--body-file", str(body_file)]

    def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
        if cmd[0] == "fake-editor":
            editor_path = pathlib.Path(cmd[1])
            original = editor_path.read_text(encoding="utf-8")
            editor_path.write_text(original.replace("編集前", message), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, returncode=0)
        return _make_subprocess_fake([])(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    if route == "editor":
        monkeypatch.setenv("EDITOR", "fake-editor")
        argv = ["wi", "edit", filename]
    elif route == "append":
        argv = ["wi", "edit", "--append", filename, "--body-file", str(body_file)]
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path)

    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert "body_match" not in output
    assert "saved_body" not in output
    assert message not in output


def test_set_dependencies_reports_body_mismatch_and_omits_body_on_success(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _write_convert_awi(notes, "dependency.md")
    _write_convert_awi(notes, "success.md")
    target = _write_convert_awi(notes, "target.md")
    _disable_convert_git(monkeypatch)

    with pytest.raises(SystemExit) as success:
        atk.main(
            [
                "wi",
                "set-dependencies",
                "success.md",
                "--depends-on",
                "dependency.md",
                "--target-repo",
                "github.com/example/foo",
            ],
            home=tmp_path,
        )

    assert success.value.code == 0
    assert capsys.readouterr().out.splitlines() == [
        "成功: 依存を更新した: success.md",
        "    depends_on: dependency.md",
    ]
    original_read = wi_add.read_saved_entry_details  # noqa: SLF001
    captured: dict[str, str] = {}

    def read_after_alteration(path: pathlib.Path, *, expected_body: str) -> dict[str, object | None]:
        captured["expected"] = expected_body
        path.write_text(expected_body.replace("本文", "改文", 1), encoding="utf-8")
        return original_read(path, expected_body=expected_body)

    monkeypatch.setattr(
        wi_add,
        "read_saved_entry_details",
        read_after_alteration,
    )

    with pytest.raises(SystemExit) as mismatch:
        atk.main(
            [
                "wi",
                "set-dependencies",
                target.name,
                "--depends-on",
                "dependency.md",
                "--target-repo",
                "github.com/example/foo",
            ],
            home=tmp_path,
        )

    assert mismatch.value.code == 1
    position = captured["expected"].index("本文") + 1
    error = capsys.readouterr().err
    assert f"最初の差異: {position}文字目" in error
    assert "送信元本文:" in error
    assert "保存本文:" in error


class TestEditNoArg:
    def test_edit_no_arg_selects_max_filename(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "20240101-100000-001.md", body="旧")
        latest = _write_awi_file(notes, "20240201-100000-001.md", body="編集前")
        monkeypatch.setenv("EDITOR", "fake-editor")

        git_calls: list[_GitCall] = []

        def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if cmd[0] == "fake-editor":
                editor_path = pathlib.Path(cmd[1])
                content = editor_path.read_text(encoding="utf-8")
                editor_path.write_text(content.replace("編集前", "編集後"), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, returncode=0, stdout=b"", stderr=b"")
            git_calls.append({"cmd": list(cmd), "kwargs": dict(kwargs)})
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "edit"], home=tmp_path)

        assert exc_info.value.code == 0
        commit_cmd = [c["cmd"] for c in git_calls if "commit" in c["cmd"]][0]
        assert "chore: edit wi item" in commit_cmd
        add_cmd = [c["cmd"] for c in git_calls if c["cmd"][:2] == ["git", "add"]][0]
        assert str(latest.relative_to(notes)) in add_cmd

    def test_edit_no_arg_exits_on_empty_inbox(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)
        monkeypatch.setenv("EDITOR", "fake-editor")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "edit"], home=tmp_path)

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert "inbox" in captured.err


class TestStartProcessingSingle:
    def test_single_file_moved_to_processing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "start-processing", "fb-001.md"], home=tmp_path)

        assert exc_info.value.code == 0
        assert "state: processing\n" in (notes / "2026/10/fb-001.md").read_text(encoding="utf-8")
        commit_cmd = [c["cmd"] for c in git_calls if "commit" in c["cmd"]][0]
        assert "chore: start processing 1 entry" in commit_cmd


class TestStartProcessingMissing:
    def test_missing_file_exits(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "start-processing", "nonexistent.md"], home=tmp_path)

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert "inbox・processingに存在しない" in captured.err


class TestRejectFromProcessing:
    def test_reject_from_processing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        processing = notes / "2026" / "10"
        processing.mkdir(parents=True, exist_ok=True)
        (processing / "fb-p.md").write_text(
            "---\nstate: processing\ntype: awi\ntarget_repo: github.com/example/foo\n---\n\n本文\n",
            encoding="utf-8",
        )
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "reject", "fb-p.md"], home=tmp_path)

        assert exc_info.value.code == 0
        assert "state: rejected\n" in (processing / "fb-p.md").read_text(encoding="utf-8")


def _replace_edit_message_with_body_file(command: list[str], tmp_path: pathlib.Path) -> list[str]:
    if command[1] != "edit":
        return command
    body_file = tmp_path / "body.md"
    body_file.write_text(command[3], encoding="utf-8")
    return [*command[:3], "--body-file", str(body_file)]


class TestTargetRepoVerification:
    @pytest.mark.parametrize(
        "command",
        [
            ["wi", "edit", "fb-001.md", "編集後"],
            ["wi", "adopt", "fb-001.md"],
            ["wi", "reject", "fb-001.md"],
            ["wi", "start-processing", "fb-001.md"],
            ["wi", "rm", "fb-001.md"],
        ],
        ids=["edit", "adopt", "reject", "start-processing", "remove"],
    )
    @pytest.mark.parametrize("target_repo_kind", ["legacy-path", "canonical-url"])
    def test_active_entry_with_legacy_target_repo_accepts_equivalent_target(
        self,
        command: list[str],
        target_repo_kind: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        local_repo = tmp_path / "target-repo"
        local_repo.mkdir()
        _write_awi_file(notes, "fb-001.md", target_repo=str(local_repo), body="編集前")
        target_repo = {
            "legacy-path": str(local_repo),
            "canonical-url": "github.com/example/repo",
        }[target_repo_kind]
        git_calls: list[_GitCall] = []
        fallback = _make_subprocess_fake(git_calls)

        def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
            if cmd[-3:] == ["remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(cmd, 0, "https://github.com/example/repo.git\n", "")
            return fallback(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake_run)

        command = _replace_edit_message_with_body_file(command, tmp_path)

        with pytest.raises(SystemExit) as exc_info:
            atk.main([*command, "--target-repo", target_repo], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 0

    @pytest.mark.parametrize("target_repo_kind", ["legacy-path", "canonical-url"])
    def test_processing_entry_with_legacy_target_repo_accepts_equivalent_target_on_return(
        self,
        target_repo_kind: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        local_repo = tmp_path / "target-repo"
        local_repo.mkdir()
        path = _write_awi_file(notes, "fb-001.md", target_repo=str(local_repo))
        processing = notes / "2026" / "10"
        processing.mkdir(parents=True, exist_ok=True)
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8")
        target_repo = {
            "legacy-path": str(local_repo),
            "canonical-url": "github.com/example/repo",
        }[target_repo_kind]
        fallback = _make_subprocess_fake([])

        def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
            if cmd[-3:] == ["remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(cmd, 0, "https://github.com/example/repo.git\n", "")
            return fallback(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "return-to-inbox", "fb-001.md", "--target-repo", target_repo],
                home=tmp_path,
                now=_FIXED_DT,
            )

        assert exc_info.value.code == 0

    @pytest.mark.parametrize(
        "command",
        [
            ["wi", "edit", "fb-001.md", "編集後"],
            ["wi", "adopt", "fb-001.md"],
            ["wi", "reject", "fb-001.md"],
            ["wi", "start-processing", "fb-001.md"],
            ["wi", "rm", "fb-001.md"],
        ],
        ids=["edit", "adopt", "reject", "start-processing", "remove"],
    )
    def test_active_entry_with_legacy_target_repo_rejects_different_target(
        self,
        command: list[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        local_repo = tmp_path / "target-repo"
        local_repo.mkdir()
        _write_awi_file(notes, "fb-001.md", target_repo=str(local_repo), body="編集前")
        fallback = _make_subprocess_fake([])

        def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
            if cmd[-3:] == ["remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(cmd, 0, "https://github.com/example/repo.git\n", "")
            return fallback(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake_run)
        command = _replace_edit_message_with_body_file(command, tmp_path)

        with pytest.raises(SystemExit) as exc_info:
            atk.main([*command, "--target-repo", "github.com/example/other"], home=tmp_path, now=_FIXED_DT)

        assert exc_info.value.code == 2
        assert "target_repoが一致しない" in capsys.readouterr().err

    def test_processing_entry_with_legacy_target_repo_rejects_different_target_on_return(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        local_repo = tmp_path / "target-repo"
        local_repo.mkdir()
        path = _write_awi_file(notes, "fb-001.md", target_repo=str(local_repo))
        processing = notes / "2026" / "10"
        processing.mkdir(parents=True, exist_ok=True)
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8")
        fallback = _make_subprocess_fake([])

        def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
            if cmd[-3:] == ["remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(cmd, 0, "https://github.com/example/repo.git\n", "")
            return fallback(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "return-to-inbox", "fb-001.md", "--target-repo", "github.com/example/other"],
                home=tmp_path,
                now=_FIXED_DT,
            )

        assert exc_info.value.code == 2
        assert "target_repoが一致しない" in capsys.readouterr().err

    def test_unresolvable_saved_target_repo_exits_2_without_traceback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo=str(tmp_path / "missing-repo"))
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "adopt", "fb-001.md", "--target-repo", "github.com/example/repo"],
                home=tmp_path,
                now=_FIXED_DT,
            )

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert "target_repoが一致しない" in captured.err
        assert "Traceback" not in captured.err

    @pytest.mark.parametrize(
        "command",
        [
            ["wi", "adopt", "fb-dup.md"],
            ["wi", "reject", "fb-dup.md"],
            ["wi", "rm", "--force", "fb-dup.md"],
        ],
        ids=["adopt", "reject", "remove"],
    )
    def test_resolved_processing_entry_is_verified_with_other_inbox_entry(
        self,
        command: list[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "inbox-other.md", target_repo="github.com/example/foo")
        processing = notes / "2026" / "10"
        processing.mkdir(parents=True, exist_ok=True)
        processing_path = processing / "fb-dup.md"
        processing_path.write_text(
            "---\nstate: processing\ntarget_repo: github.com/example/other\ntype: awi\n---\n\nprocessing本文\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main([*command, "--target-repo", "github.com/example/foo"], home=tmp_path)

        assert exc_info.value.code == 2
        assert "target_repoが一致しない" in capsys.readouterr().err
        assert processing_path.exists()

    def test_edit_verifies_resolved_processing_entry_with_other_inbox_entry(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "inbox-other.md", target_repo="github.com/example/foo")
        processing = notes / "2026" / "10"
        processing.mkdir(parents=True, exist_ok=True)
        processing_path = processing / "fb-dup.md"
        processing_path.write_text(
            "---\nstate: processing\ntarget_repo: github.com/example/other\ntype: awi\n---\n\nprocessing本文\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("EDITOR", "fake-editor")
        editor_calls: list[list[str]] = []

        def fake_run(cmd: list[str], *_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if cmd[0] == "fake-editor":
                editor_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "edit", "fb-dup.md", "--target-repo", "github.com/example/foo"],
                home=tmp_path,
            )

        assert exc_info.value.code == 2
        assert "target_repoが一致しない" in capsys.readouterr().err
        assert not editor_calls

    def test_adopt_mismatch_exits_2(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt", "fb-001.md", "--target-repo", "github.com/other/repo"], home=tmp_path)

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert "target_repoが一致しない" in captured.err
        assert (notes / "2026/10/fb-001.md").exists()
        assert "state: inbox\n" in (notes / "2026/10/fb-001.md").read_text(encoding="utf-8")

    def test_adopt_match_succeeds(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt", "fb-001.md", "--target-repo", "github.com/example/foo"], home=tmp_path)

        assert exc_info.value.code == 0
        assert "state: adopted\n" in (notes / "2026/10/fb-001.md").read_text(encoding="utf-8")

    def test_reject_mismatch_exits_2(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "reject", "fb-001.md", "--target-repo", "github.com/other/repo"], home=tmp_path)

        assert exc_info.value.code == 2
        assert (notes / "2026/10/fb-001.md").exists()

    def test_rm_mismatch_exits_2(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "rm", "fb-001.md", "--target-repo", "github.com/other/repo"], home=tmp_path)

        assert exc_info.value.code == 2
        assert (notes / "2026/10/fb-001.md").exists()

    def test_start_processing_mismatch_exits_2(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "start-processing", "fb-001.md", "--target-repo", "github.com/other/repo"],
                home=tmp_path,
            )

        assert exc_info.value.code == 2
        assert (notes / "2026/10/fb-001.md").exists()

    def test_edit_mismatch_exits_2(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo", body="編集前")
        monkeypatch.setenv("EDITOR", "fake-editor")
        editor_calls: list[list[str]] = []

        def fake_run(cmd: list[str], *_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if cmd[0] == "fake-editor":
                editor_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "edit", "fb-001.md", "--target-repo", "github.com/other/repo"], home=tmp_path)

        assert exc_info.value.code == 2
        assert not editor_calls

    def test_unspecified_target_repo_is_noop(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt", "fb-001.md"], home=tmp_path)

        assert exc_info.value.code == 0
        assert "state: adopted\n" in (notes / "2026/10/fb-001.md").read_text(encoding="utf-8")

    def test_adopt_bare_stem_mismatch_exits_2(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt", "fb-001", "--target-repo", "github.com/other/repo"], home=tmp_path)
        assert exc_info.value.code == 2
        assert "state: inbox\n" in (notes / "2026/10/fb-001.md").read_text(encoding="utf-8")


def test_set_dependencies_warns_about_missing_dependency(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    for name in ("entry.md", "first.md"):
        _write_convert_awi(notes, name)
    _disable_convert_git(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            [
                "wi",
                "set-dependencies",
                "entry.md",
                "--add=first.md",
                "--add=missing.md",
                "--target-repo=github.com/example/foo",
            ],
            home=tmp_path,
        )

    assert exc_info.value.code == 0
    err = capsys.readouterr().err
    assert "entry.mdのdepends_onが参照するmissing.mdは取り込み先に実在しません" in err
    assert "first.md" not in err
