import os
import pathlib

import platformdirs
import pytest

from agent_toolkit._common import state_paths


@pytest.mark.skipif(os.name == "nt", reason="XDG_STATE_HOMEの規則はWindows以外で働く")
@pytest.mark.parametrize("condition", ["unset", "absolute", "empty"])
def test_state_dir_follows_xdg_state_home_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, condition: str
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    values = {"absolute": str(tmp_path / "state"), "empty": ""}
    if condition == "unset":
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_STATE_HOME", values[condition])

    expected = {
        "unset": pathlib.Path(platformdirs.user_state_dir("agent-toolkit", appauthor=False)),
        "absolute": tmp_path / "state" / "agent-toolkit",
        "empty": pathlib.Path(platformdirs.user_state_dir("agent-toolkit", appauthor=False)),
    }[condition]
    assert state_paths.state_dir() == expected
    assert state_paths.lock_dir() == expected / "locks"


def test_state_dir_uses_local_app_data_on_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """Windowsでは`LOCALAPPDATA`配下の`agent-toolkit`を使う。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    assert state_paths.state_dir(os_name="nt") == tmp_path / "local" / "agent-toolkit"
