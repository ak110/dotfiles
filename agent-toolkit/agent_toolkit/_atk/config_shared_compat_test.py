from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._atk import config_screen, config_settings
from agent_toolkit._atk.config_sharing_test import _Hosts, _hosts, _isolate_platformdirs
from agent_toolkit._common import usage_settings
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.config_support import _main

__all__ = ["_hosts", "_isolate_platformdirs"]

_EXECUTE = "execute_models"
_CLAUDE_MEDIUM = "claude:opus[1m]/medium"
_CLAUDE_LOW = "claude:sonnet/low"


def _shared_path(hosts: _Hosts, name: str) -> pathlib.Path:
    return hosts.notes[name] / config_settings.SHARED_SETTINGS_FILENAME


def _seed(hosts: _Hosts, values: dict[str, object]) -> None:
    path = _shared_path(hosts, "a")
    path.write_text(json.dumps(values) + "\n", encoding="utf-8")
    git.commit_all(hosts.notes["a"], "fixture: shared settings written by newer version")
    git.run_git(hosts.notes["a"], "push")


def test_legacy_shared_writer_keeps_all_seven_stage_keys(hosts: _Hosts, capsys: pytest.CaptureFixture[str]) -> None:
    third = hosts.tmp_path / "notes-c"
    git.run_git(hosts.tmp_path, "clone", str(hosts.tmp_path / "notes.git"), str(third))
    git.run_git(third, "config", "user.name", "c")
    git.run_git(third, "config", "user.email", "c@example.invalid")
    hosts.notes["c"] = third

    hosts.use("a")
    saved = dict.fromkeys(usage_settings.STAGE_MODEL_KEYS, _CLAUDE_MEDIUM)
    saved.update({_EXECUTE: "future-engine:opaque-alphabet", "review_models": ""})
    _seed(hosts, saved | {"unknown_experiment": "drop", "serve_port": "34567"})
    hosts.write_local("b", {_EXECUTE: _CLAUDE_LOW})
    hosts.use("b")
    assert _main(hosts.tmp_path, "config", "get", _EXECUTE) == 0
    assert capsys.readouterr().out == _CLAUDE_LOW + "\n"
    assert config_screen.settings_snapshot(hosts.tmp_path)["settings"][_EXECUTE]["host_reason"]

    for name, mode in (("a", "false"), ("b", "true"), ("c", "false")):
        hosts.use(name)
        assert _main(hosts.tmp_path, "config", "set", "claude_code_mode", mode) == 0
        expected = saved | ({"claude_code_mode": "false"} if mode == "false" else {})
        assert json.loads(_shared_path(hosts, name).read_text(encoding="utf-8")) == expected
    assert hosts.local("b") == {_EXECUTE: _CLAUDE_LOW}
    path = _shared_path(hosts, "c")
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert config_settings.load_shared_settings(path) == {"claude_code_mode": "false", "write_models": _CLAUDE_MEDIUM}
    assert _main(hosts.tmp_path, "config", "set", "write_models", "--clear") == 0

    hosts.use("a")
    assert json.loads(_shared_path(hosts, "a").read_text(encoding="utf-8")) == {
        key: value for key, value in disk.items() if key != "write_models"
    }


def test_legacy_writer_stops_on_malformed_preserved_key(hosts: _Hosts, capsys: pytest.CaptureFixture[str]) -> None:
    hosts.use("a")
    _seed(hosts, {_EXECUTE: [_CLAUDE_MEDIUM], "claude_code_mode": "false"})
    hosts.use("b")
    before = _shared_path(hosts, "b").read_bytes()
    assert _main(hosts.tmp_path, "config", "set", "claude_code_mode", "true") == 2
    assert _EXECUTE in capsys.readouterr().err
    assert _shared_path(hosts, "b").read_bytes() == before
    hosts.use("a")
    assert _shared_path(hosts, "a").read_bytes() == before


def test_old_writer_does_not_create_a_staged_shared_key(hosts: _Hosts) -> None:
    hosts.use("a")
    hosts.write_local("a", {_EXECUTE: _CLAUDE_LOW})
    assert _main(hosts.tmp_path, "config", "set", "claude_code_mode", "false") == 0
    hosts.use("b")
    assert json.loads(_shared_path(hosts, "b").read_text(encoding="utf-8")) == {"claude_code_mode": "false"}
    assert hosts.local("a") == {_EXECUTE: _CLAUDE_LOW}
