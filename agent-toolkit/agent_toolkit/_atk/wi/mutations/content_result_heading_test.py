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
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=_BODY, source="process-wi")
    draft = tmp_path / "append.md"
    draft.write_text("## 観測結果\n\n追記の本文。\n", encoding="utf-8")
    assert _run(["entry.md", "--append", "--body-file", str(draft)], tmp_path) == 0
    appended = _body(path)
    assert "## 処理結果\n\n## 観測結果" in appended

    replacement = tmp_path / "replace.md"
    replacement.write_text(appended.replace("追記の本文。", "追記の本文を直した。"), encoding="utf-8")
    assert _run(["entry.md", "--body-file", str(replacement)], tmp_path) == 0
    assert "## 処理結果\n\n## 観測結果\n\n追記の本文を直した。" in _body(path)


@pytest.mark.parametrize("second_branch", ["", "merge_branch: fix/result\n"])
def test_append_merge_results(notes: pathlib.Path, tmp_path: pathlib.Path, second_branch: str) -> None:
    path = _write_awi_file(notes, "entry.md", body=_BODY)
    draft = tmp_path / "append.md"
    args = ["entry.md", "--append", "--body-file", str(draft)]
    original = path.read_bytes().replace(b"\n", b"\r\n")
    path.write_bytes(original)
    first = "## 実装と検証の結果（2026-12-17 11:12）\n\n変更内容と検証結果。"
    second = "## 実装と検証の結果（2026-12-17 11:13）\n\nCIの状態。"
    draft.write_text(f"---\nmerge_branch: fix/result\n---\n\n{first}", encoding="utf-8")
    assert _run([*args, "--dry-run"], tmp_path) == 0
    assert path.read_bytes() == original
    assert _run(args, tmp_path) == 0
    assert original.split(b"---\r\n", 2)[2] in path.read_bytes()
    draft.write_text(
        f"---\n{second_branch}merge_local_verification: /tmp/result\nmerge_ci_workflow: build\n---\n{second}",
        encoding="utf-8",
    )
    assert _run(args, tmp_path) == 0
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    data, body = parsed
    assert data["merge_branch"] == "fix/result"
    assert data["merge_local_verification"] == "/tmp/result"
    assert data["merge_ci_workflow"] == "build"
    assert body.index(_BODY) < body.index(first) < body.index(second)
    assert "merge_" not in body


@pytest.mark.parametrize(
    ("metadata", "heading", "reason"),
    [
        ("---\nmerge_branch: fix/result\nstate: inbox\n---\n", "新しい結果", "state"),
        ("---\nowner: other\n---\n", "新しい結果", "owner"),
        ("---\nmerge_branch: null\n---\n", "新しい結果", "merge_branch"),
        ("---\nmerge_branch: [\n---\n", "反映内容と反映先", "frontmatter"),
    ],
)
def test_reject_invalid_result_append(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], metadata: str, heading: str, reason: str
) -> None:
    path = _write_awi_file(notes, "entry.md", body=_BODY)
    original = path.read_bytes()
    draft = tmp_path / "append.md"
    draft.write_text(f"{metadata}## {heading}\n\n別の本文。", encoding="utf-8")
    assert _run(["entry.md", "--append", "--body-file", str(draft)], tmp_path) != 0
    error = capsys.readouterr().err
    assert reason in error
    assert "次の操作" in error
    assert path.read_bytes() == original


def test_append_horizontal_rule_without_frontmatter(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _write_awi_file(notes, "entry.md", body=_BODY)
    draft = tmp_path / "append.md"
    draft.write_text("---\n通常の追記。", encoding="utf-8")
    assert _run(["entry.md", "--append", "--body-file", str(draft)], tmp_path) == 0
    assert "---\n通常の追記。" in _body(path)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("agent", [False, True])
def test_append_ignores_result_heading_inside_nested_fence(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, agent: bool, newline: str
) -> None:
    if not agent:
        monkeypatch.delenv("AI_AGENT")
    quoted = "````markdown\n```\n## 処理結果\n````"
    path = _write_awi_file(notes, "entry.md", body=f"{_BODY}\n\n{quoted}\n\n## 処理結果\n\n既存の記録\n")
    path.write_bytes(path.read_bytes().replace(b"\n", newline.encode()))
    draft = tmp_path / "append.md"
    draft.write_text("## 追記: 補足\n\n足した内容\n", encoding="utf-8")

    assert _run(["entry.md", "--append", "--body-file", str(draft)], tmp_path) == 0

    saved = path.read_text(encoding="utf-8")
    assert quoted in saved
    before, _, after = saved.partition(quoted)[2].partition("## 処理結果")
    assert "足した内容" in (after if agent else before)


def test_append_with_history_and_result_keeps_one_result_heading(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=_BODY, source="process-wi")
    draft = tmp_path / "append.md"
    draft.write_text("## 経緯: 調査\n\n調べた順序。\n\n## 処理結果\n\n直した。\n", encoding="utf-8")
    assert _run(["entry.md", "--append", "--body-file", str(draft)], tmp_path) == 0
    body = _body(path)
    assert body.count("## 処理結果") == 1
    assert "## 処理結果\n\n直した。" in body
