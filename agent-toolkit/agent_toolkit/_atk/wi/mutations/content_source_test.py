import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._testing.wi_bodies import AGENT_AWI_SECTIONS
from agent_toolkit._testing.wi_mutations_content_support import _AGENT_ENVIRONMENT_VARIABLES, _edit_body_args
from agent_toolkit._testing.wi_mutations_support import _write_uwi_entry
from agent_toolkit.atk_test import _GitCall, _make_subprocess_fake, _setup_notes, _write_awi_file

_EDITED_AWI_BODY = f"# 編集後\n\n{AGENT_AWI_SECTIONS}"


class TestEditNoEditor:
    def test_no_editor_exits(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        monkeypatch.delenv("EDITOR", raising=False)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "edit", "fb-001.md"], home=tmp_path)

        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "EDITOR" in captured.err


class TestNoninteractiveEdit:
    @pytest.mark.parametrize("entry_type", ["awi", "uwi"])
    @pytest.mark.parametrize(
        ("stored_source", "replacement", "agent_environment", "accepted"),
        [
            ("human", "human", True, True),
            (None, "human", True, False),
            ("agent", "human", True, False),
            ("human", "agent", True, False),
            ("implement", "user", True, False),
            ("agent", "human", False, False),
        ],
    )
    def test_public_edit_human_source_contract(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        entry_type: str,
        stored_source: str | None,
        replacement: str,
        agent_environment: bool,
        accepted: bool,
    ) -> None:
        notes = _setup_notes(tmp_path)
        if entry_type == "awi":
            path = _write_awi_file(notes, "entry.md", body="編集前", source=stored_source)
        else:
            source_line = f"\nsource: {stored_source}" if stored_source is not None else ""
            path = _write_uwi_entry(
                notes,
                "entry.md",
                frontmatter="target_repo: github.com/example/foo\ntype: uwi\nquestion_type: yes-no" + source_line,
            )
        for name in _AGENT_ENVIRONMENT_VARIABLES:
            monkeypatch.delenv(name, raising=False)
        if agent_environment:
            monkeypatch.setenv("AI_AGENT", "1")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        saved_source = stored_source
        body = _EDITED_AWI_BODY if entry_type == "awi" and saved_source != "human" else "編集後"
        message = f"---\nsource: {replacement}\n---\n\n{body}"
        with pytest.raises(SystemExit) as edited:
            atk.main(_edit_body_args(tmp_path, path.name, message), home=tmp_path)
        assert edited.value.code == 0
        parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        assert parsed[0].get("source") == saved_source
        assert "編集後" in parsed[1]
        assert ("編集前のsourceを保って保存する" in capsys.readouterr().err) is not accepted

    def test_awi_body_updates_without_editor_and_preserves_metadata(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "fb-001.md", body="編集前", source="session-review")
        monkeypatch.delenv("EDITOR", raising=False)
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(_edit_body_args(tmp_path, "fb-001.md", _EDITED_AWI_BODY), home=tmp_path)

        assert exc_info.value.code == 0
        assert path.read_text(encoding="utf-8") == (
            "---\nstate: inbox\ntarget_repo: github.com/example/foo\ntype: awi\nsource: session-review\n---\n\n"
            f"{_EDITED_AWI_BODY}\n"
        )

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_agent_environment_preserves_missing_source_on_edit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        dry_run: bool,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "fb-001.md", body="人間が入力した要求。")
        original = path.read_text(encoding="utf-8")
        monkeypatch.setenv("AI_AGENT", "1")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        message = "人間が入力した要求。\n\n## 処理結果\n\n確認した結果。"
        args = _edit_body_args(tmp_path, "fb-001.md", message)

        with pytest.raises(SystemExit) as exc_info:
            atk.main([*args, *(["--dry-run"] if dry_run else [])], home=tmp_path)

        assert exc_info.value.code == 0
        expected = original if dry_run else original + "\n## 処理結果\n\n確認した結果。\n"
        assert path.read_text(encoding="utf-8") == expected

    @pytest.mark.parametrize("source", [None, "test"])
    @pytest.mark.parametrize("replacement", ["", "''", "[]"])
    def test_agent_environment_normalizes_invalid_explicit_source_on_edit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        source: str | None,
        replacement: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "fb-001.md", body="編集前", source=source)
        monkeypatch.setenv("AI_AGENT", "1")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        message = f"---\nsource: {replacement}\n---\n\n{_EDITED_AWI_BODY}"

        with pytest.raises(SystemExit) as exc_info:
            atk.main(_edit_body_args(tmp_path, "fb-001.md", message), home=tmp_path)

        assert exc_info.value.code == 0
        saved = path.read_text(encoding="utf-8")
        assert (f"source: {source}" in saved) if source else ("source:" not in saved)
        assert "編集後" in saved
        assert "編集前のsourceを保って保存する" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("fields", "with_target", "exit_code", "diagnostic"),
        [
            ({"source": None, "target_repo": None}, True, 1, "sourceの明示が必須"),
            ({"source": None}, False, 1, "sourceの明示が必須"),
            ({"target_repo": None}, False, 1, "target_repoが無い"),
            ({"target_repo": "github.com/example/other"}, True, 2, "target_repoが一致しない"),
        ],
    )
    def test_interactive_awi_rejects_missing_source_or_wrong_target(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        fields: dict[str, str | None],
        with_target: bool,
        exit_code: int,
        diagnostic: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "fb-001.md", body="編集前", source="test")
        original = path.read_text(encoding="utf-8")
        monkeypatch.setenv("AI_AGENT", "1")
        monkeypatch.setenv("EDITOR", "fake-editor")
        git_calls: list[_GitCall] = []
        fallback = _make_subprocess_fake(git_calls)

        def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
            if cmd[0] == "fake-editor":
                parsed = frontmatter_parser.parse_frontmatter(original)
                assert parsed is not None
                metadata, _ = parsed
                new = {key: value for key, value in (metadata | fields).items() if value is not None}
                pathlib.Path(cmd[-1]).write_text(frontmatter_parser.serialize_frontmatter(new, "編集後\n"), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, returncode=0)
            return fallback(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc_info:
            args = ["wi", "edit", "fb-001.md"]
            if with_target:
                args.extend(["--target-repo", "github.com/example/foo"])
            atk.main(args, home=tmp_path)

        assert exc_info.value.code == exit_code
        assert diagnostic in capsys.readouterr().err
        assert path.read_text(encoding="utf-8") == original
        assert not [call for call in git_calls if "commit" in call["cmd"]]

    def test_agent_environment_preserves_source_by_edit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        missing = _write_awi_file(notes, "missing.md", body="編集前")
        existing = _write_awi_file(notes, "existing.md", body="編集前", source="old")
        monkeypatch.setenv("AI_AGENT", "1")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        for filename, source in (("missing.md", "new"), ("existing.md", "changed")):
            message = f"---\nsource: {source}\n---\n\n{_EDITED_AWI_BODY}"
            with pytest.raises(SystemExit) as exc_info:
                atk.main(_edit_body_args(tmp_path, filename, message), home=tmp_path)
            assert exc_info.value.code == 0

        assert "source:" not in missing.read_text(encoding="utf-8")
        assert "source: old" in existing.read_text(encoding="utf-8")
