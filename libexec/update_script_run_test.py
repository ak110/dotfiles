import os
import pathlib
import sys

import pytest
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_script_run  # noqa: E402  # pylint: disable=wrong-import-position


@pytest.mark.parametrize("directory", ["Scripts", "bin"])
def test_child_environment_drops_only_own_environment_from_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, directory: str
) -> None:
    prefix = tmp_path / ".tmpabcd" / "environments-v2" / "update-script-run-0123"
    entries = [str(prefix / directory), str(tmp_path / "first"), str(prefix / directory) + os.sep, str(tmp_path / "second")]
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "python"))
    monkeypatch.setenv("PATH", os.pathsep.join(entries))

    environment = update_script_run._child_environment("console")  # pylint: disable=protected-access

    assert environment["PATH"] == os.pathsep.join([str(tmp_path / "first"), str(tmp_path / "second")])
    assert environment["_DOTFILES_UV_STDERR"] == "console"


def test_child_environment_keeps_path_outside_virtual_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "python"))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "python"))
    path = os.pathsep.join([str(tmp_path / "python" / "bin"), str(tmp_path / "other")])
    monkeypatch.setenv("PATH", path)

    assert update_script_run._child_environment("3")["PATH"] == path  # pylint: disable=protected-access
