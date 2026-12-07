import json
import os

import psutil
import pytest

from agent_toolkit._atk import config_env, config_secret_readers, config_settings
from agent_toolkit._common import agents_generation_index, env_values, process_identity, state_paths
from agent_toolkit._testing.config_support import _config_file, _isolate_platformdirs, _main

_ = _isolate_platformdirs

_SECRETS = {
    "claude_credits_env": ("ANTHROPIC_API_KEY=fixture-credits-key-31", "ANTHROPIC_BASE_URL=https://credits.example.invalid"),
    "claude_payg_env": ("ANTHROPIC_AUTH_TOKEN=fixture-payg-token-47", "AWS_REGION=fixture-region-59"),
    "weekly_research_x_env": ("X_BEARER_TOKEN=fixture-x-token-83", "X_ACCOUNT=fixture-account-97"),
}


def _dummy_values(key: str) -> list[str]:
    return [line.partition("=")[2] for line in _SECRETS[key]]


@pytest.mark.parametrize("key", _SECRETS)
def test_saved_secret_is_absent_from_file_and_restored_by_readers(tmp_path, capsys, key):
    assert _main(tmp_path, "config", "set", key, "\n".join(_SECRETS[key])) == 0
    stored = _config_file(tmp_path).read_text(encoding="utf-8")
    assert [value for value in _dummy_values(key) if value in stored] == []
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", key) == 0
    shown = capsys.readouterr().out
    secret_name = _SECRETS[key][0].partition("=")[0]
    assert f"{secret_name}=[REDACTED]" in shown and _dummy_values(key)[0] not in shown
    assert env_values.read(config_env.reference(key)) == env_values.parse("\n".join(_SECRETS[key]))


def test_plaintext_secrets_move_without_changing_other_keys(tmp_path):
    original = {
        "claude_payg_env": "\n".join(_SECRETS["claude_payg_env"]),
        "weekly_research_x_env": "\n".join(_SECRETS["weekly_research_x_env"]),
        "remote_hosts": "alpha,beta",
        "agents_concurrency": "claude=2",
    }
    path = _config_file(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(original), encoding="utf-8")
    assert config_settings.obfuscate_stored_secrets() is True
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert {key: stored[key] for key in ("remote_hosts", "agents_concurrency")} == {
        "remote_hosts": "alpha,beta",
        "agents_concurrency": "claude=2",
    }
    text = path.read_text(encoding="utf-8")
    assert [
        value for key in ("claude_payg_env", "weekly_research_x_env") for value in _dummy_values(key) if value in text
    ] == []
    assert config_settings.load_config_strict() == original
    assert config_settings.obfuscate_stored_secrets() is False


def test_secrets_stay_plaintext_while_a_legacy_reader_runs(tmp_path):
    current = psutil.Process()
    start_id = process_identity.start_id(current)
    assert start_id is not None
    directory = state_paths.state_dir() / "services" / "agents-server-isolated-fixture"
    with agents_generation_index.locked_index(directory) as data:
        data["generations"]["legacy"] = {
            "generation": "legacy",
            "version": "2.350.0.12385",
            "root": str(tmp_path / "plugin"),
            "ready": True,
            "process": f"{os.getpid()}:{start_id.rsplit(':', 1)[-1]}",
            "epoch": 1,
        }
    assert config_secret_readers.ready() is False
    assert _main(tmp_path, "config", "set", "claude_payg_env", "\n".join(_SECRETS["claude_payg_env"])) == 0
    assert _dummy_values("claude_payg_env")[0] in _config_file(tmp_path).read_text(encoding="utf-8")
    assert config_settings.obfuscate_stored_secrets() is False
    with agents_generation_index.locked_index(directory) as data:
        data["generations"]["legacy"]["version"] = ".".join(map(str, config_secret_readers.OBFUSCATED_READER_MINIMUM))
    assert config_secret_readers.ready() is True
    assert config_settings.obfuscate_stored_secrets() is True
    assert _dummy_values("claude_payg_env")[0] not in _config_file(tmp_path).read_text(encoding="utf-8")
