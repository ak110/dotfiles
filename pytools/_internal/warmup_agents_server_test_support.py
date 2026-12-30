import json
import pathlib
import subprocess

import pytest
from agent_toolkit._common import (
    plugin_environment_cleanup,
)

from pytools._internal import common as _common
from pytools._internal import warmup_agents_server as _warmup
from pytools._internal.warmup_agents_server import _StartupOutcome as _STARTUP_OUTCOME

from ._test_helpers import _FakeResult, command_matches

_PLUGIN_ID = "agent-toolkit@ak110-dotfiles"


def _write_script(path: pathlib.Path) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    if path.name == "agents_server_mcp.py":
        root = path.parents[1]
        launcher = root / "scripts" / "launch.py"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text("# /// script\n# ///\n", encoding="utf-8")
        (root / "scripts" / "launch.py.lock").write_text("version = 1\n", encoding="utf-8")
    return path


def _publish_release(repository: pathlib.Path, name: str = "current") -> pathlib.Path:
    marketplace = repository / ".local-plugin-marketplace"
    root = marketplace / "releases" / name / "agent-toolkit"
    for relative in ("agent_toolkit/agents_server_mcp.py", "agent_toolkit/atk.py", "scripts/atk.cmd"):
        _write_script(root / relative)
    catalogue = marketplace / ".claude-plugin" / "marketplace.json"
    catalogue.parent.mkdir(parents=True, exist_ok=True)
    source = f"./{root.relative_to(marketplace).as_posix()}"
    catalogue.write_text(json.dumps({"plugins": [{"name": "agent-toolkit", "source": source}]}), encoding="utf-8")
    return root


def _main_checkout_config(path: pathlib.Path) -> dict[str, str]:
    return {"repositories": json.dumps({"github.com/ak110/dotfiles": {"path": str(path), "edit": "allow"}})}


def _codex_list_json(*entries: dict[str, object]) -> str:
    return json.dumps({"installed": list(entries)}, ensure_ascii=False)


def _setup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    *,
    codex_entries: tuple[dict[str, object], ...] = ({"pluginId": _PLUGIN_ID, "version": "1.0.0", "enabled": True},),
    codex_returncode: int = 0,
    published: bool = True,
    warmup_returncode: int | None = 0,
) -> list[list[str]]:
    monkeypatch.setattr(_common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name))
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(_warmup.config_settings, "load_config_strict", lambda: _main_checkout_config(tmp_path))
    monkeypatch.setattr(plugin_environment_cleanup, "_process_references", lambda: ([], []))

    async def ready(_command):
        return _STARTUP_OUTCOME(True, "起動確認済み")

    monkeypatch.setattr(_warmup, "_check_startup", ready)
    monkeypatch.setattr(_warmup.plugin_warmup.codex_runtime, "find_runtime_launcher", lambda: pathlib.Path("codex"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(_warmup.install_codex_plugins, "CODEX_HOME", tmp_path / "codex")

    if published:
        _publish_release(tmp_path)

    python = tmp_path / "python"
    python.write_text("", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run_subprocess(cmd: list[str], **_kwargs: object) -> _FakeResult | None:
        calls.append(cmd)
        if command_matches(cmd, ["codex", "plugin", "list"]):
            return _FakeResult(returncode=codex_returncode, stdout=_codex_list_json(*codex_entries))
        if command_matches(cmd, ["uv", "python", "find"]):
            return _FakeResult(returncode=0, stdout=f"{python}\n")
        if warmup_returncode is None:
            return None
        return _FakeResult(returncode=warmup_returncode)

    monkeypatch.setattr(_common, "run_subprocess", fake_run_subprocess)

    async def check_command(command):
        result = fake_run_subprocess(list(command))
        completed = (
            None
            if result is None
            else subprocess.CompletedProcess(list(command), result.returncode, result.stdout, result.stderr)
        )
        return _warmup.plugin_warmup.CommandOutcome(list(command), completed, 0)

    monkeypatch.setattr(_warmup.plugin_warmup, "check_command", check_command)
    return calls


def _codex_script(codex_home: pathlib.Path, version: str) -> pathlib.Path:
    return (
        codex_home
        / "plugins"
        / "cache"
        / "ak110-dotfiles"
        / "agent-toolkit"
        / version
        / "agent_toolkit"
        / "agents_server_mcp.py"
    )


def _warmed(calls: list[list[str]]) -> list[str]:
    return [cmd[-2] for cmd in calls if cmd[-1:] == ["--check-dependencies"]]


def _prepared(calls: list[list[str]]) -> list[str]:
    return [cmd[-1] for cmd in calls if "--prepare" in cmd]
