import json
from pathlib import Path

import pytest

from agent_toolkit._atk import config_screen, config_settings
from agent_toolkit._testing.config_support import _isolate_platformdirs

__all__ = ["_isolate_platformdirs"]


def test_private_terms_follow_the_shared_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "shared.json"
    monkeypatch.setattr(config_settings, "shared_settings_path", lambda **_kwargs: path)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_PRIVATE_TERMS", '["override"]')
    assert "private_terms" in config_settings.SHARED_SETTING_KEYS
    assert "AGENT_TOOLKIT_CONFIG_PRIVATE_TERMS" not in config_settings.config_environment_variable_names()
    assert not config_settings.saved_private_terms()
    value = '["架空", "Qz", "架空"]'
    path.write_text(json.dumps({"private_terms": value}), encoding="utf-8")
    assert config_settings.saved_private_terms() == ("架空", "Qz")
    path.write_text("{", encoding="utf-8")
    assert not config_settings.saved_private_terms()


def test_private_terms_screen_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_settings, "shared_settings_path", lambda **_kwargs: None)
    for value in ('["架空", "Qz"]', '["Qz"]', "[]"):
        config_screen.update_settings({"action": "set", "key": "private_terms", "value": value})
        assert config_screen.saved_setting_value("private_terms") == value
        assert config_settings.saved_private_terms() == tuple(json.loads(value))


@pytest.mark.parametrize("value", ["{}", '[""]', '[" "]', "[1]", "not-json"])
def test_reject_invalid_private_terms(value: str) -> None:
    with pytest.raises(ValueError, match="非公開の語"):
        config_settings.validate_mutable_setting("private_terms", value)
