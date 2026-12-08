"""atk wi parserの契約を検証する。"""

from __future__ import annotations

import datetime
import os
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.atk_support import (
    _ATK_PATH,
    _isolate_agent_and_managed_temp_environment,
    _make_subprocess_fake,
    _setup_notes,
    _write_awi_file,
    _write_uwi_file,
)

__all__ = ["_isolate_agent_and_managed_temp_environment"]


def test_cli_local_path_filter_counts_legacy_and_current_uwis(
    tmp_path: pathlib.Path,
) -> None:
    notes = _setup_notes(tmp_path)
    local_repo = tmp_path / "repo"
    git_repository.init_repository(local_repo, origin="git@github.com:example/repo.git")
    _write_uwi_file(notes, "legacy.md", target_repo=str(local_repo), question="旧形式")
    _write_uwi_file(notes, "current.md", target_repo="github.com/example/repo", question="現行形式")
    _write_uwi_file(notes, "other.md", target_repo="github.com/example/other", question="対象外")
    env = dict(os.environ)
    env["AGENT_TOOLKIT_PRIVATE_NOTES"] = str(notes)

    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(_ATK_PATH),
            "wi",
            "list",
            "--count",
            f"--target-repo={local_repo}",
            "--skip-pull",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout == "2\n"
    assert not result.stderr


class TestMutationTargetRepoParserOption:
    @pytest.mark.parametrize(
        ("top_command", "subcommand", "argv_tail"),
        [
            ("wi", "adopt", ["20260714-000001-001.md"]),
            ("wi", "reject", ["20260714-000001-001.md"]),
            ("wi", "rm", ["20260714-000001-001.md"]),
            ("wi", "edit", ["20260714-000001-001.md"]),
            ("wi", "start-processing", ["20260714-000001-001.md"]),
            ("wi", "return-to-inbox", ["20260714-000001-001.md"]),
        ],
    )
    def test_accepts_target_repo(self, top_command: str, subcommand: str, argv_tail: list[str]) -> None:
        """6種のmutation系サブコマンドすべてが`--target-repo`を受理する。"""
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        args = parser.parse_args([top_command, subcommand, "--target-repo", "github.com/foo/bar", *argv_tail])
        expected = "github.com/foo/bar" if subcommand == "edit" else ["github.com/foo/bar"]
        assert args.target_repo == expected

    def test_edit_rejects_message(self) -> None:
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["wi", "edit", "20260714-000001-001.md", "更新本文"])
        assert exc_info.value.code == 2

    def test_edit_accepts_append_option(self) -> None:
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        args = parser.parse_args(["wi", "edit", "--append", "20260714-000001-001.md", "--body-file", "body.md"])
        assert args.append is True
        assert args.filename == "20260714-000001-001.md"
        assert args.body_file == "body.md"

    def test_edit_accepts_body_file(self) -> None:
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        args = parser.parse_args(["wi", "edit", "entry.md", "--body-file", "body.md"])
        assert args.body_file == "body.md"

    def test_return_to_inbox_uses_main_injected_time(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        entry = wi_entry_files.write_awi(notes, "entry.md", state="processing", target_repo="github.com/example/foo")
        entry.write_text(entry.read_text(encoding="utf-8") + "\n## 再確認の手順\n\n上流の公開を確かめる。\n", encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        now = datetime.datetime(2026, 8, 12, 3, 4, 5, tzinfo=datetime.UTC)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "return-to-inbox", "entry.md", "--recheck"],
                home=tmp_path,
                now=now,
            )

        assert exc_info.value.code == 0
        content = entry.read_text(encoding="utf-8")
        assert _wi_entries.entry_state_of(entry, content) == "inbox"
        assert "cooldown_until: '2026-08-13T03:04:05+00:00'" in content

    def test_edit_without_message_remains_interactive(self) -> None:
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        args = parser.parse_args(["wi", "edit", "20260714-000001-001.md"])
        assert args.filename == "20260714-000001-001.md"
        assert args.body_file is None

    def test_commit_has_no_target_repo_option(self) -> None:
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["wi", "commit", "--target-repo", "github.com/foo/bar"])
        assert exc_info.value.code == 2


def test_repeatable_wi_filters_preserve_all_values() -> None:
    parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
    args = parser.parse_args(
        [
            "wi",
            "list",
            "--target-repo=github.com/example/foo",
            "--target-repo=github.com/example/bar",
            "--type=awi",
            "--type=uwi",
            "--status=inbox",
            "--status=hold",
            "--answered=yes",
            "--answered=no",
            "--source=human",
            "--source=!session-review",
        ]
    )

    assert args.target_repo == ["github.com/example/foo", "github.com/example/bar"]
    assert args.type == ["awi", "uwi"]
    assert args.status == ["inbox", "hold"]
    assert args.answered == ["yes", "no"]
    assert args.source == ["human", "!session-review"]


@pytest.mark.parametrize("subcommand", ("adopt", "reject", "rm"))
def test_note_and_note_file_are_mutually_exclusive(subcommand: str) -> None:
    """3つの状態変更コマンドは文字列メモとファイルメモの併用を構文解析時に拒否する。"""
    parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["wi", subcommand, "entry.md", "--note=本文", "--note-file=/tmp/note.txt"])

    assert exc_info.value.code == 2


def test_note_file_preserves_utf8_text(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    entry = _write_awi_file(notes, "entry.md")
    note_file = tmp_path / "note.txt"
    note = '1行目\n"引用"と`backtick`と$記号\n'
    note_file.write_text(note, encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "adopt", "entry.md", "--note-file", str(note_file)], home=tmp_path)

    assert exc_info.value.code == 0
    assert f"- メモ: {note}" in entry.read_text(encoding="utf-8")
    assert _wi_entries.entry_state_of(entry) == "adopted"


@pytest.mark.parametrize("invalid_bytes", (None, b"\xff"))
def test_note_file_read_error_precedes_environment_changes(
    tmp_path: pathlib.Path,
    invalid_bytes: bytes | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """存在しないまたはUTF-8でないメモはprivate-notesの準備前に拒否する。"""
    note_file = tmp_path / "note.txt"
    if invalid_bytes is not None:
        note_file.write_bytes(invalid_bytes)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "reject", "entry.md", "--note-file", str(note_file)], home=tmp_path)

    assert exc_info.value.code == 2
    assert not (tmp_path / "private-notes").exists()
    message = capsys.readouterr().err
    assert f"--note-fileをUTF-8として読み込めません: {note_file}:" in message
    cause = "Errno 2" if invalid_bytes is None else "invalid start byte"
    assert cause in message
    assert "対象ファイルの存在・読取権限・UTF-8の文字コードを確認" in message
    assert message.count("同じ--note-file付きコマンドを再実行してください") == 1


@pytest.mark.parametrize("subcommand", ("adopt", "reject", "rm"))
def test_note_file_rejects_relative_path_before_environment_changes(
    tmp_path: pathlib.Path,
    subcommand: str,
) -> None:
    """相対メモパスはprivate-notesの準備前に3コマンドで拒否する。"""
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", subcommand, "entry.md", "--note-file=note.txt"], home=tmp_path)

    assert exc_info.value.code == 2
    assert not (tmp_path / "private-notes").exists()


def test_set_dependencies_parser_accepts_repeated_dependencies() -> None:
    parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
    args = parser.parse_args(["wi", "set-dependencies", "awi.md", "--depends-on", "first", "--depends-on", "second.md"])
    assert args.filename == "awi.md"
    assert args.depends_on == ["first", "second.md"]


class TestUwiAddSourceOptionParser:
    def test_accepts_source(self) -> None:
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        args = parser.parse_args(["wi", "add", "--type=uwi", "--source", "session-hold"])
        assert args.source == "session-hold"


class TestAddTargetRepoOptionParser:
    @pytest.mark.parametrize("type_option", [[], ["--type=uwi"]])
    def test_add_accepts_target_repo(self, type_option: list[str]) -> None:
        parser = atk._build_parser()  # pylint: disable=protected-access  # noqa: SLF001
        args = parser.parse_args(["wi", "add", *type_option, "--target-repo", "github.com/foo/bar"])
        assert args.target_repo == "github.com/foo/bar"


class TestSpaceSeparatedOptionWithoutWarning:
    @pytest.mark.parametrize("subcommand", ("adopt", "reject"))
    def test_successful_space_separated_call_emits_no_format_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        subcommand: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", subcommand, "fb-001.md", "--note", "memo"], home=tmp_path)

        assert exc_info.value.code == 0
        assert "VALUE形式" not in capsys.readouterr().err


@pytest.mark.parametrize("subcommand", ("adopt", "reject"))
@pytest.mark.parametrize("kind", ("awi", "uwi"))
@pytest.mark.parametrize("via_file", (False, True), ids=("note", "note-file"))
def test_transition_note_with_unfilled_reference_is_rejected(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    subcommand: str,
    kind: str,
    via_file: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    entry = (_write_awi_file if kind == "awi" else _write_uwi_file)(notes, "entry.md")
    before = entry.read_text(encoding="utf-8")
    note = "統合 {{integrated_head_short}}\n"
    note_file = tmp_path / "note.txt"
    note_file.write_text(note, encoding="utf-8")
    option = ["--note-file", str(note_file)] if via_file else ["--note", note]
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", subcommand, "entry.md", *option], home=tmp_path)

    assert exc_info.value.code == 2
    message = capsys.readouterr().err
    assert "1行目の{{integrated_head_short}}" in message
    assert "--note-file={{expand-file:<絶対パス>}}" in message
    assert entry.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("subcommand", ("adopt", "reject"))
def test_transition_note_with_quoted_reference_or_plain_name_is_accepted(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, subcommand: str
) -> None:
    notes = _setup_notes(tmp_path)
    entry = _write_awi_file(notes, "entry.md")
    note = "`{{integrated_head_short}}`の置き換えを直した。integrated_head_shortは確定値になる。\n"
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", subcommand, "entry.md", "--note", note], home=tmp_path)

    assert exc_info.value.code == 0
    assert f"- メモ: {note}" in entry.read_text(encoding="utf-8")
