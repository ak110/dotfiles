import pathlib
import subprocess

import pytest
from _pytest.capture import CaptureResult

from agent_toolkit import atk
from agent_toolkit.atk_test import _GitCall, _make_subprocess_fake, _setup_notes


def _run_wi(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, code: int, argv: list[str]) -> CaptureResult[str]:
    """公開入口で`atk`を実行し、終了コードを確かめて出力を返す。"""
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path)
    assert exc_info.value.code == code
    return capsys.readouterr()


class TestShowStatePrefixedFilename:
    @pytest.mark.parametrize("state", ["inbox", "processing", "hold", "adopted", "rejected"])
    def test_state_prefix_reports_hint(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        state: str,
    ) -> None:
        _setup_notes(tmp_path)
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        captured = _run_wi(capsys, tmp_path, 2, ["wi", "show", f"{state}/fb-001.md", "--target-repo=all"])
        assert "状態名を除いたファイル名を指定する: fb-001.md" in captured.err
        assert not git_calls

    def test_unknown_prefix_keeps_common_validation(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)

        captured = _run_wi(capsys, tmp_path, 2, ["wi", "show", "unknown/fb-001.md"])
        assert "不正なファイル名" in captured.err

    def test_traversal_keeps_common_validation(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)

        captured = _run_wi(capsys, tmp_path, 2, ["wi", "show", "inbox/.."])
        assert "不正なファイル名" in captured.err
