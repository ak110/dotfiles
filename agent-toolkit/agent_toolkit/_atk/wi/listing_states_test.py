# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import datetime
import pathlib
import subprocess

import pytest
from _pytest.capture import CaptureResult

from agent_toolkit import atk
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit._testing.wi_listing_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit._testing.wi_show_support import _write_awi_state_file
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


class TestListStatusFilter:
    @pytest.mark.parametrize(
        ("answered", "expected_suffix", "excluded_suffix"),
        [
            ("yes", "002.md", "001.md"),
            ("no", "001.md", "002.md"),
        ],
    )
    def test_answered_status_filter(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        answered: str,
        expected_suffix: str,
        excluded_suffix: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-002.md", question="q2", answer="回答あり\n")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--type=uwi", f"--answered={answered}"])
        assert f"{_FIXED_TIMESTAMP}-{expected_suffix}" in captured.out
        assert f"{_FIXED_TIMESTAMP}-{excluded_suffix}" not in captured.out

    def test_active_covers_hold_for_both_types(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        hold_dir = entry_path(notes, "fb-hold.md", fallback_date=datetime.date(2026, 10, 1)).parent
        hold_dir.mkdir(parents=True, exist_ok=True)
        (hold_dir / "fb-hold.md").write_text(
            "---\nstate: hold\ntype: awi\ntarget_repo: github.com/example/foo\n---\n\nhold本文\n",
            encoding="utf-8",
        )
        (hold_dir / "uwi-hold.md").write_text(
            "---\nstate: hold\ntype: uwi\ntarget_repo: github.com/example/foo\n---\n\n## 質問\n\nhold質問\n",
            encoding="utf-8",
        )

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--status=active", "--no-jsonl"])
        assert "fb-hold.md" in captured.out
        assert "uwi-hold.md" in captured.out

    def test_status_all_outputs_every_uwi(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-002.md", question="q2", answer="回答あり\n")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--type=uwi", "--status=all"])
        assert f"{_FIXED_TIMESTAMP}-001.md" in captured.out
        assert f"{_FIXED_TIMESTAMP}-002.md" in captured.out

    def test_status_answered_does_not_affect_awi(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="本文1")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--answered=yes"])
        assert "# awi" not in captured.out
        assert f"{_FIXED_TIMESTAMP}-001.md" not in captured.out

    @pytest.mark.parametrize("status", ["invalid", "planning", "editing"])
    def test_status_rejects_unknown_and_withdrawn_states(self, tmp_path: pathlib.Path, status: str) -> None:
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", f"--status={status}"], home=tmp_path)

        assert exc_info.value.code == 2

    @pytest.mark.parametrize("argv", [["list"], ["show", "--all"], ["grep", "本文"]], ids=["list", "show", "grep"])
    def test_state_and_status_resolve_to_the_same_filter(
        self, argv: list[str], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-inbox.md", body="inbox本文")
        _write_awi_state_file(notes, "adopted", "fb-adopted.md", body="adopted本文")

        by_state = _run_wi(capsys, tmp_path, 0, ["wi", *argv, "--state=active"])
        by_status = _run_wi(capsys, tmp_path, 0, ["wi", *argv, "--status=active"])

        assert by_state.out == by_status.out
        assert "fb-inbox.md" in by_state.out
        assert "fb-adopted.md" not in by_state.out
