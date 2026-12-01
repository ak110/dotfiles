from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._atk import claude_code_mode
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main

__all__ = ["_isolate_platformdirs"]

_SETTINGS = """{
  "env": {
    "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1",
    "OTHER": "kept"
  },
  "theme":   "dark"
}
"""


@pytest.fixture(name="settings_path")
def _settings_path(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    directory = tmp_path / "claude"
    directory.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(directory))
    path = directory / "settings.json"
    path.write_text(_SETTINGS, encoding="utf-8")
    return path


def test_config_set_rewrites_only_code_mode_of_user_settings(
    tmp_path: pathlib.Path, settings_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(tmp_path, "config", "set", "claude_code_mode", "false") == 0
    assert settings_path.read_text(encoding="utf-8") == _SETTINGS.replace('_MODE": "1"', '_MODE": "0"')
    assert _main(tmp_path, "config", "set", "claude_code_mode", "true") == 0
    assert settings_path.read_text(encoding="utf-8") == _SETTINGS
    capsys.readouterr()


@pytest.mark.parametrize(
    ("content", "mode"),
    [
        ('{"env": {"OTHER": "x"}}', "false"),
        ('{"env": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "0"}}', "false"),
        ("{broken", "false"),
    ],
)
def test_sync_leaves_settings_without_mismatch(
    settings_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, content: str, mode: str
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CODE_MODE", mode)
    settings_path.write_text(content, encoding="utf-8")
    assert claude_code_mode.sync_user_settings() is None
    assert settings_path.read_text(encoding="utf-8") == content


def test_sync_rewrites_whole_file_when_key_appears_twice(settings_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CODE_MODE", "false")
    content = {"env": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"}, "other": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"}}
    settings_path.write_text(json.dumps(content), encoding="utf-8")
    assert claude_code_mode.sync_user_settings() == (settings_path, "0")
    assert json.loads(settings_path.read_text(encoding="utf-8")) == {
        "env": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "0"},
        "other": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"},
    }
