import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config, config_settings
from agent_toolkit._common import env_values, mcp_environment, proxy_environment


def test_mcp_setting_names_follow_public_config_keys(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_app_server(*_args, **_kwargs):
        pytest.fail("設定一覧でCodex app-serverを起動した")

    monkeypatch.setattr(config.codex_models, "with_app_server", unexpected_app_server)
    with pytest.raises(SystemExit) as exited:
        atk.main(["config", "show"])
    assert exited.value.code == 0
    baseline = capsys.readouterr().out.splitlines()
    paths = {"config_dir", "state_dir", "data_dir", "private_notes"}
    keys = {line.partition(" ")[0] for line in baseline} - paths
    setting_names = config.config_environment_variable_names()
    names = mcp_environment.environment_variable_names(setting_names)
    assert "AGENT_TOOLKIT_CONFIG_GOOGLE_CREDITS_PERMITTED" not in names
    stored_only = {*env_values.GEMINI_KEYS, "ops_sources", "private_terms"}
    for key in stored_only:
        assert f"AGENT_TOOLKIT_CONFIG_{key.upper()}" not in names
    for key in keys - stored_only:
        assert f"AGENT_TOOLKIT_CONFIG_{key.upper()}" in names
        config.resolve_mutable_setting(key)
    assert set(config_settings.MODEL_DEFAULTS).isdisjoint(keys)
    for name in setting_names:
        key = name.removeprefix("AGENT_TOOLKIT_CONFIG_").lower()
        assert key in keys or key in config_settings.MODEL_DEFAULTS
    assert not {"AGENT_TOOLKIT_CONFIG_STATE_DIR", "AGENT_TOOLKIT_CONFIG_PRIVATE_NOTES"} & set(names)
    assert proxy_environment.PROXY_ENVIRONMENT_VARIABLES is mcp_environment.PROXY_ENVIRONMENT_VARIABLES


def test_environment_names_do_not_capture_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """環境変数名の列挙は環境変数の値に左右されず、接頭辞だけが一致する未公開の名前や認証用の名前を含めない。"""
    names = mcp_environment.environment_variable_names(config.config_environment_variable_names())
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_UNPUBLISHED", "diagnostic-value")
    monkeypatch.setenv("DIAGNOSTIC_TOKEN", "diagnostic-secret")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "diagnostic-owner")
    assert mcp_environment.environment_variable_names(config.config_environment_variable_names()) == names
    assert not {"AGENT_TOOLKIT_CONFIG_UNPUBLISHED", "DIAGNOSTIC_TOKEN", "AGENT_TOOLKIT_OWNER_SESSION"} & set(names)
