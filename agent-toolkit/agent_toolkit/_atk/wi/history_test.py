import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import attachments, history, observation_record, sync
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.wi_entry_files import entry_path

leaf_git_commands = git.leaf_git_commands
pytestmark = pytest.mark.usefixtures("leaf_git_commands")
_NAME = "20261210-040000-001.md"
_HEADER = "---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: inbox\n---\n\n"
_RESUME = f"## {observation_record.OBSERVATION_RESUME_HEADING}\n"
_END = observation_record.END
_STORAGE = sync.Storage(local_only=True)


def _prepare(tmp_path: pathlib.Path, body: str) -> tuple[pathlib.Path, pathlib.Path]:
    notes = git.init_repository(tmp_path / "notes", initial_branch="main")
    item = entry_path(notes, _NAME, state="inbox")
    item.write_bytes((_HEADER + body).encode())
    git.commit_all(notes, "WI")
    return notes, item


def test_migrate_only_reviewed_sections_and_recover(tmp_path: pathlib.Path) -> None:
    kept = "# 仕様\n\n## 追記: ユーザー補足\n\n対象を維持\n\n## 処理結果\n\n判断\n"
    old = f"{_RESUME}旧版\n{_END}\n"
    current = f"{_RESUME}最新版\n{_END}\n\n## ユーザーコメント\n\n補足\n"
    notes, item = _prepare(tmp_path, kept + "## 延期\n\n旧方針\n" + old + "残す行\n" + current)
    original = item.read_bytes()
    sections = observation_record.sections(original.decode())
    reviewed = frozenset(s.start for s in sections if s.heading == "延期")
    assert history.migrate(notes, item, original, reviewed, storage=_STORAGE)
    assert item.read_bytes() == (_HEADER + kept + "残す行\n" + current).encode()
    assert observation_record.latest_lines(item.read_text()) == ["最新版"]
    saved = attachments.read_attachment(notes, _NAME, "history.md")[0].decode()
    assert "旧方針" in saved and old in saved and "最新版" not in saved and "ユーザー" not in saved
    assert not history.migrate(notes, item, original, reviewed, storage=_STORAGE)
    assert not history.migrate(notes, item, item.read_bytes(), frozenset(), storage=_STORAGE)
    assert git.git_output(notes, "status", "--porcelain") == ""
    git.run_git(notes, "revert", "--no-edit", "HEAD")
    assert item.read_bytes() == original and not attachments.paths(notes, item.name)


def test_migration_skips_reclaimed_or_changed_item(tmp_path: pathlib.Path) -> None:
    notes, item = _prepare(tmp_path, "# 要求\n\n## 延期\n記録\n")
    original = item.read_bytes()
    start = observation_record.sections(original.decode())[0].start
    item.write_bytes(original.replace(b"state: inbox", b"state: processing\nowner:\n  id: new"))
    git.commit_all(notes, "着手")
    for expected in (original, item.read_bytes()):
        assert not history.migrate(notes, item, expected, frozenset({start}), storage=_STORAGE)
    assert not attachments.paths(notes, item.name)


def test_history_rolls_back_when_body_write_fails(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes, item = _prepare(tmp_path, "# 要求\n\n## 延期\n記録\n")
    original = item.read_bytes()
    start = observation_record.sections(original.decode())[0].start
    write = attachments.atomic_write

    def fail(path: pathlib.Path, data: bytes) -> None:
        if path == item:
            raise OSError("書込失敗")
        write(path, data)

    with monkeypatch.context() as context:
        context.setattr(attachments, "atomic_write", fail)
        with pytest.raises(OSError, match="書込失敗"):
            history.migrate(notes, item, original, frozenset({start}), storage=_STORAGE)
    assert git.git_output(notes, "status", "--porcelain") == ""
    assert not attachments.paths(notes, item.name)
    assert history.migrate(notes, item, original, frozenset({start}), storage=_STORAGE)


def test_append_archives_only_old_observation_and_charges_growth(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes, item = _prepare(tmp_path, "# 要求\n\n## 処理結果\n\n判断\n")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AI_AGENT", "1")
    draft = tmp_path / "append.md"

    def append(content: str, *options: str) -> None:
        draft.write_text(content, encoding="utf-8")
        with pytest.raises(SystemExit) as result:
            atk.main(
                [
                    "wi",
                    "edit",
                    item.name,
                    "--target-repo",
                    "github.com/example/foo",
                    "--body-file",
                    str(draft),
                    "--append",
                    *options,
                ],
                home=tmp_path,
            )
        assert result.value.code == 0

    append("## 追記: 試行\n失敗\n", "--dry-run")
    assert not attachments.paths(notes, item.name)
    append("## 経緯\n前提\n\n## 追記: 試行\n失敗\n")
    capsys.readouterr()
    for options in ([], ["--history"]):
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", "show", item.name, "--skip-pull", *options], home=tmp_path)
        assert result.value.code == 0
        shown = capsys.readouterr().out
        assert "## 経緯\n前提" in shown
        assert ("## 追記: 試行" in shown) == bool(options)
        assert "経緯: 1件" in shown
    append(f"{_RESUME}旧版\n{_END}\n")
    append(f"{_RESUME}最新版\n{_END}\n")
    text = item.read_text(encoding="utf-8")
    assert text.count(_RESUME) == 1 and "旧版" not in text and "失敗" not in text and "判断" in text
    assert observation_record.latest_lines(text) == ["最新版"]
    saved = attachments.read_attachment(notes, item.name, "history.md")[0]
    assert "## 経緯" not in saved.decode()
    assert saved.count(b"<!-- atk:history:") == 2 and "旧版" in saved.decode() and "失敗" in saved.decode()
    assert int((notes / "attachments/cumulative-bytes").read_text().split()[0]) == len(saved)


@pytest.mark.parametrize("heading", ["完成条件", "反映内容と反映先", "ユーザー指摘の逐語引用"])
def test_requirements_remain_in_body_with_mixed_history(heading: str) -> None:
    current = f"## 追記: 仕様\n\n### {heading}（追加）\n\n追加分\n"
    past = "## 追記: 実測\n\n旧測定\n"
    assert history.split(current + past) == (current, [past])
    assert history.split(current, reviewed=frozenset({0})) == (current, [])
