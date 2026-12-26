import base64
import pathlib
import sys

import pytest

from pytools._internal import common, setup_sendto_shortcuts
from pytools._internal._test_helpers import make_branching_fake as _make_branching_fake
from pytools._internal._test_helpers import make_static_fake as _make_static_fake
from pytools._internal._test_helpers import ok_result as _ok


@pytest.fixture(name="windows_home")
def _windows_home(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    tmp_path = tmp_path / "ユーザー"
    monkeypatch.setattr(setup_sendto_shortcuts.pathlib.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
    return tmp_path


def _scripts(calls: list[list[str]]) -> list[str]:
    scripts = []
    for command in calls:
        assert command[-2] == "-EncodedCommand"
        script = base64.b64decode(command[-1]).decode("utf-16le")
        assert "OutputEncoding" in script and "UTF8Encoding" in script
        scripts.append(script)
    return scripts


class TestRunSendToMissing:
    def test_sendto_dir_missing_returns_false(self, windows_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
        del windows_home
        calls: list[list[str]] = []
        monkeypatch.setattr(
            common,
            "run_subprocess",
            _make_static_fake(calls),
        )

        assert setup_sendto_shortcuts.run().changed is False
        assert not calls


class TestRunTargetMissing:
    def test_target_missing_skips_without_subprocess(
        self, windows_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        sendto = windows_home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "SendTo"
        sendto.mkdir(parents=True)

        calls: list[list[str]] = []
        monkeypatch.setattr(
            common,
            "run_subprocess",
            _make_static_fake(calls),
        )

        assert setup_sendto_shortcuts.run().changed is False
        assert not calls
        assert not (sendto / "TouchFile.lnk").exists()
        assert any(record.levelname == "WARNING" and "ターゲット未配置" in record.message for record in caplog.records)


class TestRunShortcutCreation:
    @pytest.fixture(name="prepared")
    def _prepared(self, windows_home: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
        sendto = windows_home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "SendTo"
        sendto.mkdir(parents=True)
        target = windows_home / ".local" / "bin" / "touch-file.exe"
        target.parent.mkdir(parents=True)
        target.touch()
        lnk = sendto / "TouchFile.lnk"
        return sendto, target, lnk

    @pytest.mark.windows
    @pytest.mark.skipif(sys.platform != "win32", reason="IShellLinkWで非ASCIIのターゲットを往復させる")
    @pytest.mark.usefixtures("prepared")
    def test_windows_sendto_link_round_trip(self) -> None:
        first = setup_sendto_shortcuts.run()
        assert first.changed and first.failure is None
        second = setup_sendto_shortcuts.run()
        assert not second.changed and second.failure is None

    def test_creates_shortcut_when_missing(
        self, prepared: tuple[pathlib.Path, pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
    ):
        _, target, lnk = prepared
        calls: list[list[str]] = []
        monkeypatch.setattr(
            common,
            "run_subprocess",
            _make_static_fake(calls, _ok()),
        )

        assert setup_sendto_shortcuts.run().changed is True
        cmd_strings = _scripts(calls)
        assert any("$s.Save()" in s for s in cmd_strings)
        assert any(str(target) in s for s in cmd_strings)
        assert any(str(lnk) in s for s in cmd_strings)

    def test_idempotent_when_target_matches(
        self, prepared: tuple[pathlib.Path, pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
    ):
        _, target, lnk = prepared
        lnk.touch()
        calls: list[list[str]] = []
        monkeypatch.setattr(
            common,
            "run_subprocess",
            _make_branching_fake(calls, _ok(), _ok(stdout=str(target))),
        )

        assert setup_sendto_shortcuts.run().changed is False
        cmd_strings = _scripts(calls)

        assert not any("$s.Save()" in s for s in cmd_strings)

    def test_idempotent_match_is_case_insensitive(
        self, prepared: tuple[pathlib.Path, pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
    ):
        _, target, lnk = prepared
        lnk.touch()
        calls: list[list[str]] = []
        monkeypatch.setattr(
            common,
            "run_subprocess",
            _make_branching_fake(calls, _ok(), _ok(stdout=str(target).upper())),
        )

        assert setup_sendto_shortcuts.run().changed is False
        cmd_strings = _scripts(calls)
        assert not any("$s.Save()" in s for s in cmd_strings)

    def test_overwrites_when_target_differs(
        self, prepared: tuple[pathlib.Path, pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
    ):
        _, _target, lnk = prepared
        lnk.touch()
        calls: list[list[str]] = []
        monkeypatch.setattr(
            common,
            "run_subprocess",
            _make_branching_fake(calls, _ok(), _ok(stdout=r"C:\old\touch-file.exe")),
        )

        assert setup_sendto_shortcuts.run().changed is True
        cmd_strings = _scripts(calls)
        assert any("$s.Save()" in s for s in cmd_strings)

    def test_create_failure_returns_false(
        self, prepared: tuple[pathlib.Path, pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
    ):
        _, _target, _lnk = prepared
        calls: list[list[str]] = []
        monkeypatch.setattr(
            common,
            "run_subprocess",
            _make_static_fake(calls, _ok(returncode=1)),
        )

        assert setup_sendto_shortcuts.run().changed is False

    def test_single_quote_in_path_is_escaped_in_powershell_command(
        self, windows_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ):
        sendto = windows_home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "SendTo"
        sendto.mkdir(parents=True)
        odd = windows_home / "O'Dir"
        odd.mkdir()
        target = odd / "tool.exe"
        target.touch()

        monkeypatch.setattr(
            setup_sendto_shortcuts,
            "_SHORTCUTS",
            [
                setup_sendto_shortcuts._Shortcut(  # noqa: SLF001  # グローバル定数の差し替えに必要
                    lnk_name="O'Tool.lnk",
                    target_relative=pathlib.PurePath("O'Dir") / "tool.exe",
                ),
            ],
        )

        calls: list[list[str]] = []
        monkeypatch.setattr(
            common,
            "run_subprocess",
            _make_static_fake(calls, _ok()),
        )

        assert setup_sendto_shortcuts.run().changed is True
        cmd_strings = _scripts(calls)
        assert any("O''Dir" in s for s in cmd_strings)
        assert any("O''Tool.lnk" in s for s in cmd_strings)

    def test_processes_all_entries_in_table(self, windows_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
        sendto = windows_home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "SendTo"
        sendto.mkdir(parents=True)
        target1 = windows_home / ".local" / "bin" / "tool1.exe"
        target2 = windows_home / ".local" / "bin" / "tool2.exe"
        target1.parent.mkdir(parents=True, exist_ok=True)
        target1.touch()
        target2.touch()

        monkeypatch.setattr(
            setup_sendto_shortcuts,
            "_SHORTCUTS",
            [
                setup_sendto_shortcuts._Shortcut(  # noqa: SLF001  # グローバル定数の差し替えに必要
                    lnk_name="Tool1.lnk",
                    target_relative=pathlib.PurePath(".local") / "bin" / "tool1.exe",
                ),
                setup_sendto_shortcuts._Shortcut(  # noqa: SLF001  # グローバル定数の差し替えに必要
                    lnk_name="Tool2.lnk",
                    target_relative=pathlib.PurePath(".local") / "bin" / "tool2.exe",
                ),
            ],
        )

        calls: list[list[str]] = []
        monkeypatch.setattr(
            common,
            "run_subprocess",
            _make_static_fake(calls, _ok()),
        )

        assert setup_sendto_shortcuts.run().changed is True
        cmd_strings = _scripts(calls)
        assert any("Tool1.lnk" in s and str(target1) in s for s in cmd_strings)
        assert any("Tool2.lnk" in s and str(target2) in s for s in cmd_strings)
