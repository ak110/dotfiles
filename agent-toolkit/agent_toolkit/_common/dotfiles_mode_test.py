import json
import pathlib

import platformdirs
import pytest

from agent_toolkit._common import dotfiles_mode, storage_locations


def test_mode_is_persisted_without_losing_other_settings(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"base_engine": "codex", "other": {"value": 1}}))
    monkeypatch.setattr(dotfiles_mode, "configuration_path", lambda: path)
    monkeypatch.setenv(dotfiles_mode.MODE_ENV, "full")
    assert dotfiles_mode.select("minimal") == "minimal"
    monkeypatch.delenv(dotfiles_mode.MODE_ENV)
    assert dotfiles_mode.is_minimal()
    assert json.loads(path.read_text()) == {"base_engine": "codex", "other": {"value": 1}, "dotfiles_mode": "minimal"}


@pytest.mark.parametrize("value", ["agent", "", "MINIMAL"])
def test_invalid_mode_leaves_saved_settings_unchanged(value, tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text('{"dotfiles_mode": "full"}')
    monkeypatch.setattr(dotfiles_mode, "configuration_path", lambda: path)
    with pytest.raises(ValueError):
        dotfiles_mode.select(value)
    assert path.read_text() == '{"dotfiles_mode": "full"}'


def test_standard_library_config_dir_matches_platformdirs():
    # 導入前の素のPythonはplatformdirsを読めず、標準ライブラリの解決へ切り替わる。  # pyfltr: allow-comment
    # 同じ位置を返すことを各OSで確かめる。  # pyfltr: allow-comment
    assert storage_locations.standard_library_config_dir() == pathlib.Path(
        platformdirs.user_config_dir(storage_locations.APP_NAME, appauthor=False)
    )
