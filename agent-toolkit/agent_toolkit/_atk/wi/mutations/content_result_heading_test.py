import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._testing.atk_support import _make_subprocess_fake, _setup_notes, _write_awi_file
from agent_toolkit._testing.wi_bodies import AGENT_AWI_SECTIONS

_REPO = "github.com/example/foo"
_BODY = f"# 既存の要求\n\n{AGENT_AWI_SECTIONS}"


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    return notes


def _run(arguments: list[str], home: pathlib.Path) -> int:
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "edit", *arguments], home=home)
    assert isinstance(result.value.code, int)
    return result.value.code


def _body(path: pathlib.Path) -> str:
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    return parsed[1]


def test_body_replacement_after_agent_append_keeps_empty_result_heading(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    """エージェント環境の追記が作る空の`## 処理結果`を残したまま、本文を置き換えられる。  pyfltr: allow-comment"""
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=_BODY, source="process-wi")
    draft = tmp_path / "append.md"
    draft.write_text("## 追記: 観測\n\n追記の本文。\n", encoding="utf-8")
    assert _run(["entry.md", "--append", "--body-file", str(draft)], tmp_path) == 0
    appended = _body(path)
    assert "## 処理結果\n\n## 追記: 観測" in appended

    replacement = tmp_path / "replace.md"
    replacement.write_text(appended.replace("追記の本文。", "追記の本文を直した。"), encoding="utf-8")
    assert _run(["entry.md", "--body-file", str(replacement)], tmp_path) == 0
    assert "## 処理結果\n\n## 追記: 観測\n\n追記の本文を直した。" in _body(path)
