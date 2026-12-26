import contextlib
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from agent_toolkit._common import process_tree

from pytools._internal import codex_processes, install_codex_plugins, install_codex_plugins_test

plugin_env_fixture = install_codex_plugins_test.plugin_env_fixture


@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_plugin_update_reclaims_hook_process_after_reader_start_failure(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, error_type: type[BaseException]
) -> None:
    monkeypatch.setattr(install_codex_plugins.external_web_guidance, "run", lambda _host: False)
    monkeypatch.setattr(install_codex_plugins, "_UNUSED_PLUGINS", ())
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    calls = 0

    def state(args: list[str], **_kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        if "marketplace" in args:
            return {"marketplaces": [{"name": "ak110-dotfiles", "root": str(plugin_env)}]}
        calls += 1
        return {
            "installed": [
                {"pluginId": "agent-toolkit@ak110-dotfiles", "enabled": True, "version": "1.0" if calls == 1 else "1.2.3"}
            ]
        }

    monkeypatch.setattr(install_codex_plugins, "_codex_json", state)
    monkeypatch.setattr(install_codex_plugins, "_command", lambda _args, **_kwargs: True)
    real_popen = subprocess.Popen
    children: list[subprocess.Popen[str]] = []
    rescue = contextlib.ExitStack()
    request.addfinalizer(rescue.close)

    def popen(_args: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        child = real_popen([sys.executable, "-c", "import sys; sys.stdin.read()"], **kwargs)
        children.append(child)
        for stream in (child.stdin, child.stdout):
            if stream is not None:
                rescue.callback(stream.close)
        rescue.callback(process_tree.stop_owned_process, child, context="試験")
        return child

    def fail_start(_reader: threading.Thread, **_kwargs: Any) -> None:
        raise error_type("reader start failure")

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(threading.Thread, "start", fail_start)
    if error_type is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            install_codex_plugins.run()
    else:
        assert install_codex_plugins.run().changed
        assert calls == 2
    assert len(children) == 1
    child = children[0]
    assert child.poll() is not None
    assert child.stdin is not None and child.stdin.closed
    assert child.stdout is not None and child.stdout.closed
