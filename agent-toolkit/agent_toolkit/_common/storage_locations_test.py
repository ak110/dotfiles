import pathlib
import sys

import platformdirs
import pytest

from agent_toolkit._common import storage_locations


@pytest.mark.skipif(sys.platform != "linux", reason="platformdirsを読み込まない経路はLinuxだけが使う")
@pytest.mark.parametrize("value", [None, "", "relative/state", "/absolute/xdg", "/absolute/xdg/"])
@pytest.mark.parametrize("home", ["/home/example", "/home/example/", "relative-home"])
def test_platform_directory_matches_platformdirs(monkeypatch: pytest.MonkeyPatch, value: str | None, home: str) -> None:
    """保存先の変数とホームのどの形でも、`platformdirs`と同じ位置を返す。  pyfltr: allow-comment"""
    monkeypatch.setenv("HOME", home)
    for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    actual = {
        "state": storage_locations._platform_directory("state", "example"),
        "config": storage_locations._platform_directory("config", "example"),
        "data": storage_locations._platform_directory("data", "example"),
        "cache": storage_locations._platform_directory("cache", "example"),
    }
    assert actual == {
        "state": pathlib.Path(platformdirs.user_state_dir("example", appauthor=False)),
        "config": pathlib.Path(platformdirs.user_config_dir("example", appauthor=False)),
        "data": pathlib.Path(platformdirs.user_data_dir("example", appauthor=False)),
        "cache": pathlib.Path(platformdirs.user_cache_dir("example", appauthor=False)),
    }
