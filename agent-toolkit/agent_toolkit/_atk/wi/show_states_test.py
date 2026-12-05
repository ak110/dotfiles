import pathlib
import subprocess

import pytest
from _pytest.capture import CaptureResult

from agent_toolkit import atk
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit._testing.wi_show_support import _write_awi_processing_file, _write_awi_state_file
from agent_toolkit.atk_test import _setup_notes, _write_awi_file, _write_uwi_file


def _run_wi(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, code: int, argv: list[str]) -> CaptureResult[str]:
    """公開入口で`atk`を実行し、終了コードを確かめて出力を返す。"""
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path)
    assert exc_info.value.code == code
    return capsys.readouterr()


@pytest.fixture(autouse=True)
def _git_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))


class TestShowProcessing:
    def test_single_file_follows_state_change_at_fixed_path(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_state_file(notes, "inbox", "fb-dup.md", body="保持する本文")
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "fb-dup.md"])
        assert "### fb-dup.md [processing]" in captured.out
        assert "保持する本文" in captured.out
        assert entry_path(notes, path.name) == path

    def test_all_scans_active_states_for_both_types(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-inbox.md", body="inbox本文")
        _write_awi_processing_file(notes, "fb-processing.md", body="processing本文")
        _write_awi_state_file(notes, "hold", "fb-hold.md", body="hold本文")
        held_uwi = _write_uwi_file(notes, "uwi-hold.md", question="hold UWI")
        held_uwi.write_text(
            held_uwi.read_text(encoding="utf-8").replace("state: inbox", "state: hold"),
            encoding="utf-8",
        )

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "--all"])
        assert "### fb-inbox.md" in captured.out
        assert "inbox本文" in captured.out
        assert "### fb-processing.md" in captured.out
        assert "processing本文" in captured.out
        assert "### fb-hold.md" in captured.out
        assert "hold本文" in captured.out
        assert "### uwi-hold.md" in captured.out
        assert "hold UWI" in captured.out


class TestShowProcessedStates:
    @pytest.mark.parametrize("state", ["adopted", "rejected"])
    def test_finds_processed_state_by_status(
        self, state: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_state_file(notes, state, f"fb-{state}.md", body=f"{state}本文")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", f"fb-{state}.md", f"--status={state}"])
        assert f"### fb-{state}.md" in captured.out
        assert f"{state}本文" in captured.out

    def test_default_status_still_finds_adopted_via_filename(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """`--status`未指定（省略時はactive）でもFILENAME指定時はadopted配下を探索し表示できる。

        省略時に使う`--status=active`をFILENAME単発指定分岐へ適用すると、`atk wi show <FILENAME>`
        でadopted・rejected状態のエントリを一切参照できなくなるため、単発指定は`--status`を
        迂回する契約になっている。
        """
        notes = _setup_notes(tmp_path)
        _write_awi_state_file(notes, "adopted", "fb-adopted.md", body="adopted本文")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "fb-adopted.md"])
        assert "### fb-adopted.md" in captured.out
        assert "adopted本文" in captured.out
