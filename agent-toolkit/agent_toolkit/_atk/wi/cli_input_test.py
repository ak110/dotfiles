import os
import pathlib
import subprocess
import tempfile
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import cli_input as _wi_cli_input
from agent_toolkit._atk.wi import uwi as uwi_module
from agent_toolkit._testing.atk_support import _FIXED_TIMESTAMP, _make_subprocess_fake, _write_uwi_file
from agent_toolkit.atk_test import _setup_notes, _write_awi_file


class TestIsExistingDir:
    def test_returns_false_for_oversized_name_without_raising(self) -> None:
        oversized = pathlib.Path("x" * 5000)

        assert _wi_cli_input.is_existing_dir(oversized) is False


def test_failed_copy_leaves_no_file(drafts: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    create = tempfile.NamedTemporaryFile

    def on_full_disk(**kwargs: Any) -> Any:
        created: Any = create(**kwargs)

        def write(_content: bytes) -> int:
            raise OSError("No space left on device")

        created.write = write
        return created

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", on_full_disk)
    with pytest.raises(OSError, match="No space left"):
        _wi_cli_input.copy_to_tempfile(b"body")
    assert list(drafts.iterdir()) == []


@pytest.fixture(name="drafts")
def _drafts(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    drafts = tmp_path / "drafts"
    drafts.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(drafts))
    monkeypatch.setenv("EDITOR", "fake-editor")
    return drafts


def _edit_with(monkeypatch: pytest.MonkeyPatch, old: str, new: str) -> None:
    def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
        if cmd[0] == "fake-editor":
            path = pathlib.Path(cmd[1])
            path.write_text(path.read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8")
        empty: Any = "" if kwargs.get("text") else b""
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=empty, stderr=empty)

    monkeypatch.setattr(subprocess, "run", fake_run)


@pytest.mark.parametrize(
    ("argv", "old", "new"),
    [
        (["edit", "entry.md"], "type: awi", "type: awi\npriority: 誤った値\nsource: 書いた文章"),
        (["edit", "entry.md"], "target_repo: github.com/example/foo", "source: 書いた文章"),
        (["add"], "", "---\npriority: 誤った値\n---\n\n書いた文章"),
        (["answer"], uwi_module.ANSWER_MARKER, "書いた文章"),
    ],
    ids=["edit-priority", "edit-target-repo", "add", "answer"],
)
def test_rejected_editor_content_is_kept(
    argv: list[str],
    old: str,
    new: str,
    drafts: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "entry.md", body="編集前")
    _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q?", answer=f"{uwi_module.ANSWER_MARKER}\n")
    _edit_with(monkeypatch, old, new)

    with pytest.raises(SystemExit):
        atk.main(["wi", *argv, "--target-repo=github.com/example/foo"], home=tmp_path)

    (draft,) = drafts.iterdir()
    assert "書いた文章" in draft.read_text(encoding="utf-8")
    assert f"編集内容の控えを{draft}に残した" in capsys.readouterr().err


def test_saved_editor_content_is_removed(drafts: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_awi_file(notes, "entry.md", body="編集前")
    _edit_with(monkeypatch, "編集前", "編集後")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "edit", "entry.md", "--target-repo=github.com/example/foo"], home=tmp_path)

    assert exc_info.value.code == 0
    assert "編集後" in path.read_text(encoding="utf-8")
    assert not list(drafts.iterdir())


@pytest.mark.parametrize("argv", [["add"], ["edit", "entry.md"], ["answer"]])
@pytest.mark.parametrize("mode", ["arguments", "path", "missing", "lookup"])
@pytest.mark.windows
def test_editor_command(
    argv: list[str],
    mode: str,
    drafts: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "entry.md", body="編集前")
    _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", answer=f"{uwi_module.ANSWER_MARKER}\n")
    editor = tmp_path / "my editor"
    if mode == "lookup":
        editor = tmp_path / ("code.cmd" if os.name == "nt" else "code")
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    editor.touch(mode=0o700)
    command = {"arguments": f'"{editor}" --wait', "path": str(editor), "missing": "missing-editor", "lookup": "code --wait"}
    monkeypatch.setenv("EDITOR", command[mode])
    fallback = _make_subprocess_fake([])

    def run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
        if cmd[0] == "missing-editor":
            raise FileNotFoundError(cmd[0])
        if pathlib.Path(cmd[0]) == editor:
            assert cmd[1:-1] == ([] if mode == "path" else ["--wait"])
            path = pathlib.Path(cmd[-1])
            with path.open("a", encoding="utf-8") as stream:
                stream.write("入力結果\n")
        return fallback(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", *argv, "--target-repo=github.com/example/foo"], home=tmp_path)
    err = capsys.readouterr().err
    if mode == "missing":
        assert result.value.code == 1
        assert "失敗: " in err and "次の操作: " in err and "$EDITOR" in err and "Traceback" not in err
    else:
        assert result.value.code == 0, err
    saved = [p for p in notes.rglob("*.md") if "入力結果" in p.read_text(encoding="utf-8")]
    assert len(saved) == (0 if mode == "missing" else 1)
    assert not list(drafts.iterdir())
