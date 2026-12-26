from __future__ import annotations

import json
import socket

import pytest

from agent_toolkit._atk import config as config_module
from agent_toolkit._atk import config_screen
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._testing.config_support import (
    _config_file,
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
    _saved,
    _write_config,
)

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


@pytest.mark.usefixtures("_isolate_serve_environment")
def test_serve_settings_round_trip_through_public_cli_and_serve_resolution(tmp_path, capsys):
    from agent_toolkit._atk import serve_config  # noqa: PLC0415

    assert _main(tmp_path, "config", "show") == 0
    shown = capsys.readouterr().out
    assert "serve_host 127.0.0.1\n" in shown
    assert f"serve_port {config_module.serve_default_port()}\n" in shown
    assert "remote_hosts []\n" in shown
    values = {
        "serve_host": "0.0.0.0",
        "serve_port": "28767",
        "remote_hosts": '["remote-host", "stheno"]',
    }
    for key, value in values.items():
        assert _main(tmp_path, "config", "set", key, value) == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", *values) == 0
    assert capsys.readouterr().out.splitlines() == list(values.values())
    assert serve_config.resolve_config() == serve_config.ServeConfig(
        "0.0.0.0",
        28767,
        serve_config.PlansConfig(remote_hosts=("remote-host", "stheno")),
        serve_config.SessionsConfig(remote_hosts=("remote-host", "stheno")),
    )


@pytest.mark.usefixtures("_isolate_serve_environment")
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("serve_port", "0"),
        ("serve_port", "x"),
        *(
            ("serve_host", value)
            for value in (" ", "bad value(", " localhost", "[::1]", "300.0.0.1", "http://localhost", "a..b")
        ),
        ("remote_hosts", '["a", ""]'),
    ],
)
def test_serve_settings_reject_invalid_values_without_saving(tmp_path, capsys, key, value):
    assert _main(tmp_path, "config", "set", key, value) == 2
    assert "設定値の書式が不正" in capsys.readouterr().err
    assert not _config_file(tmp_path).exists()


@pytest.mark.usefixtures("_isolate_serve_environment")
@pytest.mark.parametrize("value", ["127.0.0.1", "0.0.0.0", "::1", "localhost", "host_1.example-lan."])
def test_serve_host_replaces_an_unusable_saved_value(tmp_path, capsys, value):
    _write_config(tmp_path, {"serve_host": "bad value("})
    assert _main(tmp_path, "config", "show") == 0
    assert "serve_host bad value(\n" in capsys.readouterr().out
    assert config_screen.settings_snapshot(tmp_path)["settings"]["serve_host"]["saved"] == "bad value("
    config_screen.update_settings({"action": "set", "key": "serve_port", "value": "3000"})
    assert _main(tmp_path, "config", "set", "serve_host", value) == 0
    assert _main(tmp_path, "config", "get", "serve_host") == 0
    assert capsys.readouterr().out.splitlines()[-1] == value


@pytest.mark.usefixtures("_isolate_serve_environment")
def test_remote_hosts_reject_own_host_but_allow_removing_it(tmp_path, capsys):
    own = socket.gethostname()
    assert _main(tmp_path, "config", "set", "remote_hosts", json.dumps(["other", own])) == 2
    assert "このホスト自身" in capsys.readouterr().err
    assert not _config_file(tmp_path).exists()
    _write_config(tmp_path, {"remote_hosts": json.dumps(["other", own])})
    config_screen.update_settings({"action": "array-remove", "key": "remote_hosts", "value": own})
    assert _saved(tmp_path)["remote_hosts"] == '["other"]'
    with pytest.raises(ValueError, match="このホスト自身"):
        config_screen.update_settings({"action": "array-add", "key": "remote_hosts", "value": own})


@pytest.mark.usefixtures("_isolate_serve_environment")
def test_save_mutable_settings_reports_change_and_keeps_other_settings(tmp_path):
    _write_config(tmp_path, {"serve_port": "3000"})
    updates = {"serve_host": "localhost", "remote_hosts": '["stheno"]'}
    assert config_module.save_mutable_settings(updates)
    assert not config_module.save_mutable_settings(updates)
    assert _saved(tmp_path) == {"serve_port": "3000", **updates}
    with pytest.raises(ValueError):
        config_module.save_mutable_settings({"serve_port": "70000"})
    _config_file(tmp_path).write_text("{broken", encoding="utf-8")
    with pytest.raises(_next_action.ActionableError):
        config_module.save_mutable_settings(updates)
    assert _config_file(tmp_path).read_text(encoding="utf-8") == "{broken"
