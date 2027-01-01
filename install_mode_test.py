import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest

from pytools._internal import prune_installation

ROOT = Path(__file__).resolve().parent
_BOOTSTRAP_MODULES = tuple(
    f"agent-toolkit/agent_toolkit/{name}"
    for name in (
        "__init__.py",
        "_common/__init__.py",
        "_common/atomic_file.py",
        "_common/dotfiles_mode.py",
        "_common/storage_locations.py",
        "_common/next_action.py",
        "_common/rejection.py",
        "_common/runtime_environment.py",
    )
)


@pytest.fixture(name="published")
def _published():
    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(ROOT), **kwargs)

        def guess_type(self, path):  # noqa: ARG002
            return "text/plain; charset=utf-8"

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        yield f"http://127.0.0.1:{server.server_port}/"
        server.shutdown()
        thread.join()


def _documented_windows_command(url):
    published_at = "https://raw.githubusercontent.com/ak110/dotfiles/master/"
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    command = re.search(rf'^powershell .*-Command "(.*{re.escape(published_at)}install\.ps1.*)"$', text, re.MULTILINE)
    assert command is not None
    return command.group(1).replace(published_at, url)


@pytest.mark.linux_vm
@pytest.mark.parametrize(
    ("shell", "mode"),
    [("bash", "full"), ("bash", "minimal"), ("pwsh", "full"), ("pwsh", "minimal"), pytest.param("pwsh", None, id="readme")],
)
def test_install_entry_persists_and_transmits_mode(mode, shell, tmp_path, published):
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell}が未導入")
    home = tmp_path / "home"
    bin_directory = home / ".local/bin"
    bin_directory.mkdir(parents=True)
    for module in _BOOTSTRAP_MODULES:
        target = home / "dotfiles" / module
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / module, target)
    uv = bin_directory / "uv"
    uv.write_text(f'#!/bin/sh\nshift 6\nexec "{sys.executable}" -I -S "$@"\n')
    uv.chmod(0o755)
    chezmoi = bin_directory / "chezmoi"
    chezmoi.write_text(
        '#!/bin/sh\nif [ "$1" = init ]; then printf "%s\\n" "$AGENT_TOOLKIT_CONFIG_DOTFILES_MODE" > "$HOME/observed-mode"; fi\n'
    )
    chezmoi.chmod(0o755)
    environment = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home / "AppData/Local"),
        "XDG_CONFIG_HOME": str(home / ".config"),
    }
    environment["PATH"] = str(bin_directory) + os.pathsep + environment["PATH"]
    environment.pop("AGENT_TOOLKIT_CONFIG_DOTFILES_MODE", None)
    arguments = (
        [executable, str(ROOT / "install.sh"), "--mode", mode]
        if shell == "bash"
        else [executable, "-NoProfile", "-File", str(ROOT / "install.ps1"), "-Mode", mode]
    )
    if mode is None:
        arguments = [executable, "-NoProfile", "-Command", _documented_windows_command(published)]
        mode = "full"
    result = subprocess.run(arguments, env=environment, cwd=tmp_path, capture_output=True, text=True, check=False, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    path = home / ".config/agent-toolkit/config.json"
    saved = json.loads(path.read_text()) if path.exists() else {}
    assert saved.get("dotfiles_mode") == (None if mode == "full" else mode)
    assert (home / "observed-mode").read_text().strip() == mode


@pytest.mark.linux_vm
@pytest.mark.parametrize("linked", [True, False])
def test_windows_install_continues_after_winget_adds_chezmoi(linked, tmp_path):
    executable = shutil.which("pwsh")
    if executable is None:
        pytest.skip("pwshが未導入")
    home = tmp_path / "home"
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (home / "dotfiles").mkdir(parents=True)
    links = home / "AppData/Local/Microsoft/WinGet/Links"
    destination = links if linked else home / "elsewhere"
    scripts = {
        "git": "#!/bin/sh\n",
        "uv": "#!/bin/sh\necho full\n",
        "winget": f"#!/bin/sh\nmkdir -p '{destination}'\ncp -p '{stubs}/chezmoi.source' '{destination}/chezmoi'\n",
        "chezmoi.source": '#!/bin/sh\necho "$1" >> "$HOME/chezmoi-calls"\n',
    }
    for name, body in scripts.items():
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)
    inherited = [part for part in os.environ["PATH"].split(os.pathsep) if not (Path(part) / "chezmoi").exists()]
    environment = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home / "AppData/Local"),
        "PATH": os.pathsep.join([str(stubs), *inherited]),
    }
    arguments = [executable, "-NoProfile", "-File", str(ROOT / "install.ps1"), "-Mode", "full"]
    result = subprocess.run(arguments, env=environment, cwd=tmp_path, capture_output=True, text=True, check=False, timeout=30)
    if linked:
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert (home / "chezmoi-calls").read_text().split() == ["managed", "init"]
    else:
        assert result.returncode != 0
        assert "新しい端末を開いて" in result.stdout + result.stderr


def _render_global_mise(mode, home, *, roles=None):
    chezmoi = shutil.which("chezmoi")
    if chezmoi is None:
        pytest.skip("chezmoiが未導入")
    environment = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "AGENT_TOOLKIT_CONFIG_DOTFILES_MODE": mode,
    }
    override = [] if roles is None else ["--override-data", json.dumps({"host_roles": roles})]
    result = subprocess.run(
        [chezmoi, "execute-template", *override, "--file", str(ROOT / ".chezmoi-source/dot_config/mise/config.toml.tmpl")],
        env=environment,
        cwd=home,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return tomllib.loads(result.stdout)


def _render_global_mise_tools(mode, home, *, roles=None):
    return _render_global_mise(mode, home, roles=roles)["tools"]


@pytest.mark.parametrize("mode", ["full", "minimal"])
def test_installing_on_a_host_keeps_lock_entries_of_other_roles(mode, tmp_path):
    assert _render_global_mise(mode, tmp_path)["settings"]["lockfile_auto_prune"] is False


@pytest.mark.parametrize("mode", ["full", "minimal"])
@pytest.mark.parametrize("config_exists", [False, True])
def test_global_mise_template_contains_mode_target_set(mode, config_exists, tmp_path):
    if config_exists:
        config = tmp_path / ".config/agent-toolkit/config.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"review_model": "codex:terra/medium"}', encoding="utf-8")
    tools = _render_global_mise_tools(mode, tmp_path)
    assert {"chezmoi", "fzf", "gh", "glab", "glow", "jq", "ripgrep"} == set(tools) - (
        {
            "dotnet",
            "gcloud",
            "node",
            "npm:aws-cdk",
            "npm:@google/gemini-cli",
            "npm:typescript",
            "npm:typescript-language-server",
            "pnpm",
        }
        if mode == "full"
        else set()
    )
    assert ("node" in tools) == (mode == "full")
    assert ("pnpm" in tools) == (mode == "full")
    development = {
        "actionlint",
        "github:editorconfig-checker/editorconfig-checker",
        "pinact",
        "shellcheck",
        "shfmt",
        "typos",
    }
    assert not development & set(tools)
    project = tomllib.loads((ROOT / "mise.toml").read_text())["tools"]
    locked = tomllib.loads((ROOT / "mise.lock").read_text())["tools"]
    assert development <= project.keys()
    assert development <= locked.keys()


@pytest.mark.parametrize(("mode", "has_role"), [("full", True), ("full", False), ("minimal", True)])
def test_desktop_commander_mcp_tools_only_on_role_host_in_full_mode(mode, has_role, tmp_path):
    hostname = socket.gethostname().split(".")[0].lower()
    tools = _render_global_mise_tools(
        mode, tmp_path, roles={"desktop_commander_mcp": [hostname if has_role else f"{hostname}-other"]}
    )
    expected = {"npm:supergateway", "npm:@wonderwhy-er/desktop-commander"}
    assert expected & set(tools) == (expected if mode == "full" and has_role else set())
    locked = tomllib.loads((ROOT / ".chezmoi-source/dot_config/mise/mise.lock").read_text(encoding="utf-8"))["tools"]
    assert expected <= locked.keys()


@pytest.mark.parametrize("roles", [None, "desktop_commander_mcp"])
def test_minimal_prune_covers_every_full_only_global_tool(tmp_path, roles):
    hostname = socket.gethostname().split(".")[0].lower()
    override = None if roles is None else {roles: [hostname]}
    full = _render_global_mise_tools("full", tmp_path, roles=override)
    minimal = _render_global_mise_tools("minimal", tmp_path, roles=override)
    full_only = set(full) - set(minimal)
    assert full_only
    assert full_only <= prune_installation.FULL_TOOLS
