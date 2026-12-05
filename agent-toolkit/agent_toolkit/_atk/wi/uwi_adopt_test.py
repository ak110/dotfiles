# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._testing.wi_entry_files import entry_path as _fixed_path
from agent_toolkit._testing.wi_uwi_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit.atk_test import _FIXED_TIMESTAMP, _GitCall, _make_subprocess_fake, _setup_notes, _write_uwi_file


class TestUwiAdopt:
    def test_single_file_adopted(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q", answer="はい")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt", f"{_FIXED_TIMESTAMP}-001.md"], home=tmp_path)

        assert exc_info.value.code == 0
        assert "state: adopted\n" in _fixed_path(notes, f"{_FIXED_TIMESTAMP}-001.md").read_text(encoding="utf-8")

        commit_cmd = [c["cmd"] for c in git_calls if "commit" in c["cmd"]][0]
        assert "chore: process 1 entry (adopted)" in commit_cmd

    def test_commit_without_resolvable_worktree_stops_before_mutation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q", answer="はい")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                [
                    "wi",
                    "adopt",
                    f"{_FIXED_TIMESTAMP}-001.md",
                    "--note",
                    "UWI採用メモ",
                    "--commit",
                    "xyz9876",
                ],
                home=tmp_path,
            )

        assert exc_info.value.code == 2
        assert "state: inbox\n" in _fixed_path(notes, f"{_FIXED_TIMESTAMP}-001.md").read_text(encoding="utf-8")
        assert "対応commitを検証できる対象リポジトリ" in capsys.readouterr().err

    def test_short_commit_is_resolved_with_explicit_worktree(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q", answer="はい")
        git_calls: list[_GitCall] = []
        base_fake = _make_subprocess_fake(git_calls)
        full_oid = "c" * 40
        subject = "fix: UWI終了記録を安定化する"

        def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[Any]:
            if cmd == ["git", "-C", str(worktree), "remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(cmd, 0, "https://github.com/example/foo.git\n", "")
            if cmd == [
                "git",
                "-C",
                str(worktree),
                "rev-parse",
                "--verify",
                "--end-of-options",
                "abcdef1^{commit}",
            ]:
                return subprocess.CompletedProcess(cmd, 0, full_oid + "\n", "")
            if cmd == [
                "git",
                "-C",
                str(worktree),
                "show",
                "-s",
                "--format=%h%x00%s",
                full_oid,
            ]:
                return subprocess.CompletedProcess(cmd, 0, f"{full_oid[:9]}\0{subject}\n", "")
            return base_fake(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                [
                    "wi",
                    "adopt",
                    f"{_FIXED_TIMESTAMP}-001.md",
                    "--target-repo",
                    str(worktree),
                    "--commit=abcdef1",
                ],
                home=tmp_path,
            )
        assert exc_info.value.code == 0
        content = _fixed_path(notes, f"{_FIXED_TIMESTAMP}-001.md").read_text(encoding="utf-8")
        assert "- 対応commit作成者日時:" not in content
        assert f"- 対応commit件名: {subject}" in content
        assert f"- 対応commit: {full_oid[:9]}\n" in content
        assert full_oid not in content

    def test_multiple_files_adopted_single_commit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="a1")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-002.md", question="q2", answer="a2")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-003.md", question="q3", answer="a3")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                [
                    "wi",
                    "adopt",
                    f"{_FIXED_TIMESTAMP}-001.md",
                    f"{_FIXED_TIMESTAMP}-002.md",
                    f"{_FIXED_TIMESTAMP}-003.md",
                ],
                home=tmp_path,
            )

        assert exc_info.value.code == 0
        for name in (f"{_FIXED_TIMESTAMP}-001.md", f"{_FIXED_TIMESTAMP}-002.md", f"{_FIXED_TIMESTAMP}-003.md"):
            assert "state: adopted\n" in _fixed_path(notes, name).read_text(encoding="utf-8")

        commit_calls = [c["cmd"] for c in git_calls if c["cmd"][:2] == ["git", "commit"]]
        assert len(commit_calls) == 1
        assert "chore: process 3 entries (adopted)" in commit_calls[0]

    def test_schedules_push_after_commit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q", answer="はい")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        scheduled: list[pathlib.Path] = []
        monkeypatch.setattr(background_sync, "schedule", scheduled.append)
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "adopt", f"{_FIXED_TIMESTAMP}-001.md"], home=tmp_path)

        assert exc_info.value.code == 0
        assert not any(c["cmd"] == ["git", "push"] for c in git_calls)
        assert scheduled == [notes]


class TestUwiRm:
    def test_single_file_removed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "rm", f"{_FIXED_TIMESTAMP}-001.md"], home=tmp_path)
        assert exc_info.value.code == 0
        assert not _fixed_path(notes, f"{_FIXED_TIMESTAMP}-001.md").exists()
        commit_cmd = [c["cmd"] for c in git_calls if "commit" in c["cmd"]][0]
        assert "chore: remove 1 entry" in " ".join(commit_cmd)

    def test_note_included_in_commit_message(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))
        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "rm", f"{_FIXED_TIMESTAMP}-001.md", "--note", "誤投入"],
                home=tmp_path,
            )
        assert exc_info.value.code == 0
        commit_cmd = [c["cmd"] for c in git_calls if "commit" in c["cmd"]][0]
        assert "(理由: 誤投入)" in " ".join(commit_cmd)


_ADOPT_COMMIT = {"adopt": "chore: process 1 entry (adopted)", "rm": "chore: remove 1 entry"}


def _committed(git_calls: list[_GitCall]) -> list[list[str]]:
    return [c["cmd"] for c in git_calls if c["cmd"][:2] == ["git", "commit"]]


@pytest.mark.parametrize("action", ["adopt", "rm"])
def test_invalid_filenames_are_rejected(
    action: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    with pytest.raises(SystemExit) as traversal:
        atk.main(["wi", action, "../escape.md"], home=tmp_path)
    assert traversal.value.code == 2
    err = capsys.readouterr().err
    assert "不正なファイル名" in err or "基準ディレクトリ外" in err
    with pytest.raises(SystemExit) as missing:
        atk.main(["wi", action, "nonexistent.md"], home=tmp_path)
    assert missing.value.code == 2


@pytest.mark.parametrize("action", ["adopt", "rm"])
def test_partial_missing_file_changes_nothing(action: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    notes = _setup_notes(tmp_path)
    existing = _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="a1")
    git_calls: list[_GitCall] = []
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", action, f"{_FIXED_TIMESTAMP}-001.md", "nonexistent.md"], home=tmp_path)
    assert exc_info.value.code == 2
    assert "state: inbox\n" in _fixed_path(notes, existing.name).read_text(encoding="utf-8")
    assert not _committed(git_calls)


@pytest.mark.parametrize("action", ["adopt", "rm"])
def test_duplicate_filenames_are_processed_once_without_warning(
    action: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    name = f"{_FIXED_TIMESTAMP}-001.md"
    _write_uwi_file(notes, name, question="q", answer="はい")
    git_calls: list[_GitCall] = []
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", action, name, name], home=tmp_path)
    assert exc_info.value.code == 0
    if action == "adopt":
        assert "state: adopted\n" in _fixed_path(notes, name).read_text(encoding="utf-8")
    else:
        assert not _fixed_path(notes, name).exists()
    assert "重複がある" not in capsys.readouterr().err
    commits = _committed(git_calls)
    assert len(commits) == 1
    assert _ADOPT_COMMIT[action] in " ".join(commits[0])
