# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import os
import pathlib
import shutil
import subprocess
import sys
import unicodedata

import pytest
from _pytest.capture import CaptureResult

from agent_toolkit import atk
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit._testing.git_fakes import make_current_worktree_fake as _make_current_worktree_fake
from agent_toolkit._testing.git_fakes import make_git_remote_fake as _make_git_remote_fake
from agent_toolkit._testing.git_fakes import make_outside_worktree_fake as _make_outside_worktree_fake
from agent_toolkit._testing.wi_listing_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit.atk_test import _FIXED_TIMESTAMP, _setup_notes, _write_awi_file, _write_uwi_file


def _run_wi(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, code: int, argv: list[str]) -> CaptureResult[str]:
    """公開入口で`atk`を実行し、終了コードを確かめて出力を返す。"""
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path)
    assert exc_info.value.code == code
    return capsys.readouterr()


@pytest.fixture(autouse=True)
def _git_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))


class TestListTargetRepoFilter:
    def test_filter_matches_single_group(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")
        _write_awi_file(notes, "fb-002.md", target_repo="github.com/example/bar")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--target-repo=github.com/example/foo"])
        assert "github.com/example/foo" in captured.out
        assert "github.com/example/bar" not in captured.out

    def test_filter_matches_legacy_path_and_url_forms(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        local_repo = tmp_path / "myrepo"
        local_repo.mkdir()
        _write_awi_file(notes, "legacy.md", target_repo=str(local_repo))
        _write_awi_file(notes, "current.md", target_repo="github.com/example/myrepo")
        _write_awi_file(notes, "missing.md", target_repo=str(tmp_path / "missing"))
        monkeypatch.setattr(subprocess, "run", _make_git_remote_fake(local_repo))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", f"--target-repo={local_repo}", "--skip-pull"], home=tmp_path)

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert "legacy.md" in output
        assert "current.md" in output
        assert "missing.md" not in output

    def test_filter_expands_tilde(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/myrepo")
        monkeypatch.setenv("HOME", str(tmp_path))

        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()

        monkeypatch.setattr(subprocess, "run", _make_git_remote_fake(myrepo))

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--target-repo=~/myrepo"])
        assert captured.out == "# awi\nfb-001.md: github.com/example/myrepo [inbox/normal/ready] テスト本文\n"

    def test_filter_no_match_outputs_nothing(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--target-repo=github.com/example/nomatch"])
        assert captured.out == ""


class TestListTargetRepoDefault:
    @pytest.mark.parametrize(
        ("git_state", "extra_args", "expected"),
        [
            ("in-repo", [], {"current.md"}),
            ("in-repo", ["--target-repo=all"], {"current.md", "other.md"}),
            ("outside", [], {"current.md", "other.md"}),
        ],
    )
    def test_default_limits_to_current_repository_or_covers_all(
        self,
        git_state: str,
        extra_args: list[str],
        expected: set[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()
        _write_awi_file(notes, "current.md", target_repo="github.com/example/myrepo")
        _write_awi_file(notes, "other.md", target_repo="github.com/example/other")
        fake = _make_current_worktree_fake(myrepo) if git_state == "in-repo" else _make_outside_worktree_fake()
        monkeypatch.setattr(subprocess, "run", fake)

        output = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--skip-pull", *extra_args]).out

        assert {name for name in ("current.md", "other.md") if name in output} == expected

    def test_single_target_subcommand_rejects_all_value(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "current.md", target_repo="github.com/example/myrepo")
        monkeypatch.setattr(subprocess, "run", _make_outside_worktree_fake())

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "hold", "current.md", "--target-repo=all"], home=tmp_path)

        assert exc_info.value.code == 2
        assert "--target-repo=all" in capsys.readouterr().err


class TestListNonTtyTargetRepo:
    _LONG_REPO = "github.com/organization-name/very-long-repository-name-example"

    @staticmethod
    def _display_width(text: str) -> int:
        return sum(2 if unicodedata.east_asian_width(char) in ("W", "F", "A") else 1 for char in text)

    @pytest.mark.parametrize(("entry_type", "tty"), [("awi", False), ("awi", True), ("uwi", False)])
    def test_target_repo_is_full_when_piped_and_shortened_on_tty(
        self,
        entry_type: str,
        tty: bool,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        terminal_columns = 70
        notes = _setup_notes(tmp_path)
        body = "本文" * 80
        if entry_type == "awi":
            _write_awi_file(notes, "fb-001.md", target_repo=self._LONG_REPO, body=body)
            argv = ["wi", "list"]
        else:
            _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="", target_repo=self._LONG_REPO)
            argv = ["wi", "list", "--type=uwi", "--answered=no"]
        monkeypatch.setattr(shutil, "get_terminal_size", lambda *_args, **_kwargs: os.terminal_size((terminal_columns, 24)))
        if tty:
            monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

        lines = _run_wi(capsys, tmp_path, 0, argv).out.splitlines()

        if tty:
            assert self._LONG_REPO not in lines[-1]
            assert self._display_width(lines[-1]) <= terminal_columns
        else:
            assert any(self._LONG_REPO in line for line in lines)
            assert any(self._display_width(line) > terminal_columns for line in lines)
