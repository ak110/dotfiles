import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit.atk_test import _GitCall, _make_subprocess_fake, _setup_notes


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

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "show", f"{state}/fb-001.md", "--target-repo=all"], home=tmp_path)

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert "状態名を除いたファイル名を指定する: fb-001.md" in captured.err
        assert not git_calls

    def test_unknown_prefix_keeps_common_validation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "show", "unknown/fb-001.md"], home=tmp_path)

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert "不正なファイル名" in captured.err

    def test_traversal_keeps_common_validation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "show", "inbox/.."], home=tmp_path)

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert "不正なファイル名" in captured.err
