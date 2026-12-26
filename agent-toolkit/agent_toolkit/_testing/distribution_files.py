from __future__ import annotations

import json
import pathlib
import shutil

from agent_toolkit._common import published_distribution

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]


def copy_plugin(target: pathlib.Path) -> None:
    ignored = shutil.ignore_patterns("*_test.py", "__pycache__", "node_modules", ".*cache", ".hypothesis", ".venv")
    shutil.copytree(_PLUGIN_ROOT, target, ignore=ignored)


def replace_code_with_raising(plugin_root: pathlib.Path) -> None:
    for path in (plugin_root / "agent_toolkit").rglob("*"):
        if path.is_file():
            path.write_text("raise RuntimeError('作業ツリーの新しいバージョンを読んだ')\n", encoding="utf-8")


def write_distribution(directory: pathlib.Path, version: str) -> pathlib.Path:
    (directory / ".claude-plugin").mkdir(parents=True)
    (directory / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    for name in ("scripts/launch.py", "scripts/atk.cmd", "agent_toolkit/atk.py", "agent_toolkit/module.py"):
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(f"# {version}\n", encoding="utf-8")
    return directory.resolve()


def publish(dotfiles: pathlib.Path, name: str) -> None:
    catalog = dotfiles / published_distribution.LOCAL_MARKETPLACE / ".claude-plugin" / "marketplace.json"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    plugins = [
        {"name": "agent-basics", "source": f"./releases/{name}/agent-basics"},
        {"name": "agent-toolkit", "source": f"./releases/{name}/agent-toolkit"},
    ]
    catalog.write_text(json.dumps({"name": "ak110-dotfiles", "plugins": plugins}), encoding="utf-8")


def release(dotfiles: pathlib.Path, name: str) -> pathlib.Path:
    return (dotfiles / published_distribution.LOCAL_MARKETPLACE / "releases" / name / "agent-toolkit").resolve()


def dotfiles(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "dotfiles"
    write_distribution(root / "agent-toolkit", "1.0.0")
    for name in ("a", "b"):
        write_distribution(
            root / published_distribution.LOCAL_MARKETPLACE / "releases" / name / "agent-toolkit", f"1.0.0.{name}"
        )
    publish(root, "a")
    return root
