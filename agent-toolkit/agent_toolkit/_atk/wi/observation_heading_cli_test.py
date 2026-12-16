import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi.constants import OBSERVATION_RESUME_HEADING
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.atk_support import _FIXED_DT, _setup_notes_with_pending_commit, _write_awi_file
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args

_TITLE = f"## {OBSERVATION_RESUME_HEADING}"
_BAD = f"{_TITLE}（補足）"
_LEGACY = f"{_TITLE}（旧形式）\n\nもとからある記録。"
_NORMAL_SECTION = f"{_TITLE}\n\n新しい記録。"

pytestmark = [
    pytest.mark.usefixtures("leaf_git_commands"),
    pytest.mark.cpu_limit(2.0, reason="保存境界で前後の実Gitの隔離キューを照合するため。"),
]


@pytest.fixture
def notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    root = _setup_notes_with_pending_commit(tmp_path, pending=False)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(root))
    return root


def _add(tmp_path: pathlib.Path, *drafts: str) -> int:
    args = ["wi", "add", "--target-repo", "github.com/example/foo", "--source=human"]
    for index, text in enumerate(drafts):
        path = tmp_path / f"draft-{index}.md"
        path.write_text(text, encoding="utf-8")
        args.extend(("--body-file", str(path)))
    with pytest.raises(SystemExit) as result:
        atk.main(args, home=tmp_path, now=_FIXED_DT)
    assert isinstance(result.value.code, int)
    return result.value.code


def _append(tmp_path: pathlib.Path, name: str, content: str) -> int:
    with pytest.raises(SystemExit) as result:
        atk.main(
            [*_edit_body_args(tmp_path, name, content, append=True), "--target-repo=github.com/example/foo"], home=tmp_path
        )
    assert isinstance(result.value.code, int)
    return result.value.code


def _commit_seed(notes: pathlib.Path) -> None:
    git_repository.commit_all(notes, "Seed WI")
    git_repository.run_git(notes, "push", "origin", "main")


def _snapshot(notes: pathlib.Path) -> tuple[str, str, dict[str, bytes]]:
    files = {
        file.relative_to(notes).as_posix(): file.read_bytes()
        for pattern in ("20*/*/*.md", "attachments/**/*.md", "attachments/cumulative-bytes")
        for file in notes.glob(pattern)
        if file.is_file()
    }
    return (
        git_repository.git_output(notes, "rev-parse", "HEAD"),
        git_repository.git_output(notes, "status", "--porcelain"),
        files,
    )


def test_add_rejects_entire_submission_if_any_new_wi_has_a_suffixed_heading(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _snapshot(notes)
    assert _add(tmp_path, "# 先の原稿\n\n説明。", f"# 後の原稿\n\n{_NORMAL_SECTION}\n\n{_BAD}\n\n読まれない記録。") == 1
    error = capsys.readouterr().err
    assert "入力2:" in error and _BAD in error and f"\x60{_TITLE}\x60" in error
    assert _snapshot(notes) == before


def test_append_rejects_new_suffixed_heading_before_writing_any_history(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_awi_file(notes, "append.md", body=f"# 観測の例\n\n{_LEGACY}", source="human")
    _commit_seed(notes)
    before = _snapshot(notes)
    assert _append(tmp_path, path.name, f"## 追記: 保存しない経緯\n\n説明。\n\n{_BAD}\n\n保存しない記録。") == 1
    error = capsys.readouterr().err
    assert _BAD in error and f"\x60{_TITLE}\x60" in error
    assert _snapshot(notes) == before


def test_add_accepts_exact_and_keeps_markdown_examples(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    examples = f"> {_BAD}\n\n\x60\x60\x60md\n{_BAD}\n\x60\x60\x60\n\n### {OBSERVATION_RESUME_HEADING}（H3の例）\n\n説明。"
    code = _add(tmp_path, f"# 正しい原稿\n\n{_NORMAL_SECTION}\n\n## 別の節\n\n{examples}")
    assert code == 0
    (path,) = notes.glob("20*/*/*.md")
    body = path.read_text(encoding="utf-8")
    assert _NORMAL_SECTION in body and examples in body


def test_append_accepts_exact_heading_without_rejecting_saved_legacy_text(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _write_awi_file(notes, "append.md", body=f"# 観測の例\n\n{_LEGACY}", source="human")
    _commit_seed(notes)
    assert _append(tmp_path, path.name, f"{_NORMAL_SECTION}\n\n## 別の節\n\n説明。") == 0
    body = path.read_text(encoding="utf-8")
    assert _LEGACY in body and _NORMAL_SECTION in body and "## 別の節\n\n説明。" in body
