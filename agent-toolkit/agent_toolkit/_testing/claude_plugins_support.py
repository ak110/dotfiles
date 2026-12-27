import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._agents_server import claude_plugins
from agent_toolkit._testing.agents_server_support import ManualObserver


def _plugin(root: Path, version: str = "1.0.0") -> Path:
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin/plugin.json").write_text(
        json.dumps({"name": "agent-toolkit", "version": version}), encoding="utf-8"
    )
    (root / "skills").mkdir()
    (root / "skills/content.md").write_text("初期内容", encoding="utf-8")
    return root


def _installed(root: Path, **overrides: Any) -> dict[str, Any]:
    return {"id": "agent-toolkit@mine", "enabled": True, "scope": "user", "installPath": str(root), **overrides}


@pytest.fixture(name="inventory")
def _inventory(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(items=[], returncode=0, stdout=None, commands=[])

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        state.commands.append((command, kwargs))
        return subprocess.CompletedProcess(
            command, state.returncode, json.dumps(state.items) if state.stdout is None else state.stdout, ""
        )

    monkeypatch.setattr(claude_plugins.process_tree, "run_with_timeout", run)
    return state


@pytest.fixture(name="manual_observer")
def _manual_observer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("watchdog.observers.Observer", ManualObserver)


@pytest.fixture(autouse=True)
def _shared_watch_released() -> Iterator[None]:
    yield
    assert claude_plugins._shared_watch.observer is None


def _options(tmp_path: Path, root: Path) -> dict[str, Any]:
    return {
        "cwd": str(tmp_path),
        "cli_path": "selected-claude",
        "plugins": [{"type": "local", "path": str(root)}],
        "setting_sources": ["user"],
        "settings": '{"env":{}}',
    }


def _response(root: Path, version: str = "1.0.0") -> dict[str, Any]:
    return {
        "plugins": [
            {"name": "agent-toolkit", "path": str(root), "source": "agent-toolkit@inline", "version": version},
            {"name": "cc-plugin-agents-md", "path": "builtin", "source": "cc-plugin-agents-md@builtin"},
        ],
        "error_count": 0,
    }
