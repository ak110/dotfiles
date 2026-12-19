import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._common.quotation_heading import FORMER_QUOTATION_HEADING, QUOTATION_HEADING
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY, AGENT_AWI_SECTIONS
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args
from agent_toolkit.atk_test import _make_subprocess_fake, _setup_notes

_MERGE_UPDATE = f"---\ntype: awi\nmerge_branch: feat/example\n---\n\n{AGENT_AWI_BODY}\n"


def _processing_entry(notes: pathlib.Path, *, source: str = "process-wi", entry_type: str = "awi") -> pathlib.Path:
    directory = notes / "2026" / "10"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "fb-001.md"
    path.write_text(
        f"---\nstate: processing\ntarget_repo: github.com/example/foo\ntype: {entry_type}\nsource: {source}\n---\n\n編集前\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture(name="agent_env")
def fixture_agent_env(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    return _setup_notes(tmp_path)


def _detail(tmp_path: pathlib.Path, text: str, *args: str) -> int:
    with pytest.raises(SystemExit) as exc_info:
        atk.main([*_edit_body_args(tmp_path, "fb-001.md", text), "--detail", *args], home=tmp_path)
    return int(exc_info.value.code or 0)


def test_detail_saves_and_marks_processing_awi(agent_env: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _processing_entry(agent_env)

    assert _detail(tmp_path, f"# 詳細化した要求\n\n本文\n\n{AGENT_AWI_SECTIONS}\n") == 0
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["detailed"] in (True, "true")
    assert "詳細化した要求" in parsed[1]


@pytest.mark.parametrize(
    ("heading", "quotation", "expected"),
    [
        ("## 追記: 要求の訂正", "### ユーザー発言の逐語引用（追加）", 0),
        ("## 追記: 要求の訂正", f"### {FORMER_QUOTATION_HEADING}（追加）", 0),
        ("## 調査結果と判断根拠", "### ユーザー発言の逐語引用（追加）", 0),
        ("## 追記: 要求の訂正", "#### ユーザー発言の逐語引用（追加）", 0),
        ("## 追記: 要求の訂正", "### ユーザー発言の逐語引用", 0),
        ("## 追記: 要求の訂正", "### {{未置換}}", 1),
    ],
)
def test_detail_accepts_free_form_quotes_and_rejects_unfilled_placeholder(
    agent_env: pathlib.Path, tmp_path: pathlib.Path, heading: str, quotation: str, expected: int
) -> None:
    path = _processing_entry(agent_env)
    body = f"{AGENT_AWI_BODY}\n\n{heading}\n\n{quotation}\n\n> 元の要求を保持する。"
    original = path.read_bytes()

    assert _detail(tmp_path, body) == expected
    if expected:
        assert path.read_bytes() == original
    else:
        parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        assert parsed[0]["detailed"] in (True, "true")
        assert parsed[1].strip() == body.strip()


@pytest.mark.parametrize("saved_heading", [QUOTATION_HEADING, FORMER_QUOTATION_HEADING])
def test_detail_quoted_user_awi_without_review_record(
    agent_env: pathlib.Path, tmp_path: pathlib.Path, capsys, saved_heading: str
) -> None:
    path = _processing_entry(agent_env, source="user")
    quote = "請求書の取引日を表示する"
    old = path.read_text(encoding="utf-8") + f"\n## {saved_heading}\n\n{quote}\n"
    path.write_text(old, encoding="utf-8")
    draft = (
        f"# 詳細化した要求\n\n取引日のない行は未登録と表示する。\n\n{AGENT_AWI_SECTIONS}\n\n"
        f"## ユーザー発言の逐語引用\n\n{quote}\n"
    )

    assert _detail(tmp_path, draft) == 0
    assert "原要求の検収" not in capsys.readouterr().err
    saved = path.read_text(encoding="utf-8")
    parsed = frontmatter_parser.parse_frontmatter(saved)
    assert parsed is not None
    assert parsed[0]["source"] == "user"
    assert parsed[0]["detailed"] in (True, "true")
    assert "取引日のない行は未登録と表示する。" in parsed[1]


def test_detail_is_rejected_for_uwi(agent_env: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _processing_entry(agent_env, entry_type="uwi")
    original = path.read_text(encoding="utf-8")

    assert _detail(tmp_path, "# 置換\n") != 0
    assert path.read_text(encoding="utf-8") == original


def test_body_frontmatter_cannot_set_detailed(agent_env: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _processing_entry(agent_env)
    original = path.read_text(encoding="utf-8")

    assert _detail(tmp_path, "---\ndetailed: true\n---\n# 置換\n") != 0
    assert path.read_text(encoding="utf-8") == original


def _hold_entry(notes: pathlib.Path, header: str) -> pathlib.Path:
    path = notes / "2026" / "10" / "fb-001.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nstate: hold\ntarget_repo: github.com/example/foo\ntype: awi\n{header}---\n\n編集前\n", encoding="utf-8"
    )
    return path


@pytest.mark.parametrize(
    "header",
    [
        "source: process-wi\ndetailed: true\n",
        "source: implement\n",
        "source: implement\ndetailed: true\n",
        "source: add-awi-by-user\n",
    ],
    ids=["detailed", "implement", "implement-detailed", "add-awi-by-user"],
)
def test_agent_replaces_hold_awi_body(agent_env: pathlib.Path, tmp_path: pathlib.Path, header: str) -> None:
    path = _hold_entry(agent_env, header)
    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb-001.md", f"# 置換\n\n{AGENT_AWI_SECTIONS}\n"), home=tmp_path)
    assert (exc_info.value.code or 0) == 0
    saved = path.read_text(encoding="utf-8")
    assert "置換" in saved
    assert "state: hold" in saved


@pytest.mark.parametrize(
    "header",
    ["source: implement\n", "source: implement\ndetailed: true\n", "source: process-wi\ndetailed: true\n"],
    ids=["plain", "detailed", "other-source-detailed"],
)
def test_hold_merge_update_is_accepted(agent_env: pathlib.Path, tmp_path: pathlib.Path, header: str) -> None:
    path = _hold_entry(agent_env, header)
    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb-001.md", _MERGE_UPDATE), home=tmp_path)

    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert (exc_info.value.code or 0) == 0
    assert parsed[0]["state"] == "hold"
    assert parsed[0]["merge_branch"] == "feat/example"


def test_processing_merge_update_is_accepted(
    agent_env: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _processing_entry(agent_env, source="implement")
    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb-001.md", _MERGE_UPDATE), home=tmp_path)

    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert (exc_info.value.code or 0) == 0
    assert parsed[0]["state"] == "processing"
    assert parsed[0]["merge_branch"] == "feat/example"


def test_hold_detailed_awi_merge_update_then_unhold(agent_env: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _hold_entry(agent_env, "source: process-wi\ndetailed: true\n")
    draft = f"---\ntype: awi\nstate: hold\nmerge_branch: fix/example\n---\n\n{AGENT_AWI_BODY}\n"
    with pytest.raises(SystemExit) as edited:
        atk.main(_edit_body_args(tmp_path, "fb-001.md", draft), home=tmp_path)
    assert (edited.value.code or 0) == 0
    saved = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert saved is not None
    assert saved[0]["state"] == "hold"
    assert saved[0]["merge_branch"] == "fix/example"
    assert saved[1].strip() == AGENT_AWI_BODY.strip()

    with pytest.raises(SystemExit) as released:
        atk.main(["wi", "unhold", "fb-001.md", "--user-instruction"], home=tmp_path)
    assert (released.value.code or 0) == 0
    unheld = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert unheld is not None
    assert unheld[0]["state"] == "inbox"
    assert unheld[0]["merge_branch"] == "fix/example"
