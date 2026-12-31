import os
import pathlib
import shutil
import sys

from agent_toolkit._common import plugin_environment, process_tree


def prepare_plugin_environment(root: pathlib.Path, environment: dict[str, str], *, timeout: float | None = 60) -> pathlib.Path:
    assert environment.get(plugin_environment.RUNTIME_DATA_ENV), "試験専用のランタイム領域を指定する"
    directories = []
    for directory in os.get_exec_path(environment):
        uv = shutil.which("uv", path=directory)

        if pathlib.Path(directory).name == "shims" or (uv and pathlib.Path(uv).resolve().stem.casefold() == "mise"):
            continue
        directories.append(directory)
    search_path = os.pathsep.join(directories)
    python_directory = pathlib.Path(sys.base_prefix) / "bin" if os.name == "posix" else pathlib.Path(sys.base_prefix)
    environment["PATH"] = str(python_directory) + os.pathsep + search_path
    environment.update(UV_PYTHON=sys.executable, UV_PYTHON_DOWNLOADS="never")
    result = process_tree.run_with_timeout(
        [sys.executable, str(root / "scripts/launch.py"), "--prepare", "agent_toolkit/agents_server_mcp.py"],
        cwd=root,
        env=environment,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=timeout,
    )
    assert result.returncode == 0, result.stderr
    python = plugin_environment.prepared_python(root, environment)
    assert python is not None
    return python


def write_plugin_root(directory: pathlib.Path) -> pathlib.Path:
    directory.mkdir()
    script = directory / plugin_environment.DEPENDENCY_SCRIPT
    script.parent.mkdir()
    script.write_text('"""依存を持たない起動部分。"""\n', encoding="utf-8")
    plugin_environment.dependency_lock(directory).write_text("lock", encoding="utf-8")
    manifest = directory / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir()
    manifest.write_text('{"version":"1.0.0"}', encoding="utf-8")
    return directory


def user_data(directory: pathlib.Path) -> dict[str, str]:
    return {
        "HOME": str(directory),
        "USERPROFILE": str(directory),
        "XDG_DATA_HOME": str(directory),
        "LOCALAPPDATA": str(directory),
    }
