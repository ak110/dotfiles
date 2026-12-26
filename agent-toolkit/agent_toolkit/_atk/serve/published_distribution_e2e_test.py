from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shlex
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Generator

import psutil
import pytest

from agent_toolkit._atk import service_versions as versions
from agent_toolkit._common import process_tree, published_distribution
from agent_toolkit._testing import distribution_files, git_repository
from agent_toolkit._testing.plugin_environment_support import prepare_plugin_environment

pytestmark = [
    pytest.mark.real_host,
    pytest.mark.skipif(sys.platform == "win32", reason="常駐として導入するのはLinuxだけで、起動し直しの経路もPOSIXのもの"),
]

_STATIC = pathlib.PurePath("agent_toolkit", "_atk", "serve", "static")
_START_SECONDS = 60.0
_SUBMIT_SECONDS = 20.0


def _get(port: int, path: str) -> tuple[int, bytes]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=30) as response:
        return response.status, response.read()


def _intercept_weekly_submission(tmp_path: pathlib.Path, environment: dict[str, str]) -> pathlib.Path:
    submitted = tmp_path / "systemd-run.log"
    directory = tmp_path / "host-commands"
    directory.mkdir()
    command = directory / "systemd-run"
    command.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(submitted))}\n', encoding="utf-8")
    command.chmod(0o755)
    environment["PATH"] = f"{directory}{os.pathsep}{environment['PATH']}"
    return submitted


@contextlib.contextmanager
def _serve(dotfiles: pathlib.Path, tmp_path: pathlib.Path, *options: str) -> Generator[tuple[int, psutil.Process]]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    environment = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "VIRTUAL_ENV", "UV_FROZEN"}}
    environment["AGENT_TOOLKIT_RUNTIME_DATA"] = str(tmp_path / "runtime")
    prepare_plugin_environment(dotfiles / "agent-toolkit", environment)
    notes = git_repository.init_repository(tmp_path / "private-notes")
    environment["AGENT_TOOLKIT_PRIVATE_NOTES"] = str(notes)
    submitted = _intercept_weekly_submission(tmp_path, environment)
    launch = dotfiles / "agent-toolkit" / "scripts" / "launch.py"
    command = [sys.executable, str(launch), "agent_toolkit/atk.py", "serve", "--host", "127.0.0.1", "--port", str(port)]
    log = tmp_path / "serve.log"
    with (
        log.open("wb") as output,
        process_tree.process_scope(
            [*command, *options],
            cwd=tmp_path,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        ) as process,
    ):
        deadline = time.monotonic() + _START_SECONDS
        while versions.serve_identity("127.0.0.1", port) is None:
            assert process.poll() is None and time.monotonic() < deadline, log.read_text(encoding="utf-8")
            time.sleep(0.1)
        yield port, psutil.Process(process.pid)
        deadline = time.monotonic() + _SUBMIT_SECONDS
        while not (submitted.exists() and "weekly run" in submitted.read_text(encoding="utf-8")):
            assert process.poll() is None and time.monotonic() < deadline, "週次の作業の投入が偽のsystemd-runへ届かない"
            time.sleep(0.1)


@pytest.fixture(name="dotfiles")
def _dotfiles(tmp_path: pathlib.Path, share_package_caches: None) -> pathlib.Path:
    del share_package_caches
    root = tmp_path / "dotfiles"
    marketplace = root / published_distribution.LOCAL_MARKETPLACE
    distribution_files.copy_plugin(root / "agent-toolkit")
    distribution_files.copy_plugin(marketplace / "releases" / "a" / "agent-toolkit")
    (root / "libexec").mkdir()
    (root / "libexec" / "update_dotfiles.py").touch()
    distribution_files.publish(root, "a")
    (marketplace / published_distribution.PUBLISHED_SOURCE).write_text(json.dumps({"commit": "a" * 40}), encoding="utf-8")
    return root


def test_a_running_server_keeps_its_version_while_the_checkout_changes(dotfiles: pathlib.Path, tmp_path: pathlib.Path) -> None:
    release = distribution_files.release(dotfiles, "a")
    with _serve(dotfiles, tmp_path) as (port, process):
        assert str(release / "agent_toolkit" / "atk.py") in process.cmdline()

        distribution_files.replace_code_with_raising(dotfiles / "agent-toolkit")

        for path in ("/", "/plans", "/sessions", "/agents", "/process-loop", "/usage", "/settings"):
            assert _get(port, path)[0] == 200, path
        deadline = time.monotonic() + _START_SECONDS
        while (state := json.loads(_get(port, "/api/process-loop/repositories")[1])["state"]) == "reading":
            assert process.is_running() and time.monotonic() < deadline, "リポジトリ一覧の読み取りが終わらない"
            time.sleep(0.1)
        assert state == "ok"
        assert _get(port, "/api/settings")[0] == 200
        for name in ("process_loop.js", "settings_view.js"):
            assert _get(port, f"/static/{name}")[1] == (release / _STATIC / name).read_bytes()
        identity = versions.serve_identity("127.0.0.1", port)
        assert identity is not None
        assert identity.revision == "a" * 40
        assert identity.generation == published_distribution.serving_generation(release)


def test_launched_code_serves_the_checkout(dotfiles: pathlib.Path, tmp_path: pathlib.Path) -> None:
    with _serve(dotfiles, tmp_path, "--launched-code") as (port, process):
        assert str(dotfiles / "agent-toolkit" / "agent_toolkit" / "atk.py") in process.cmdline()
        identity = versions.serve_identity("127.0.0.1", port)
        assert identity is not None
        assert identity.generation == published_distribution.serving_generation(dotfiles / "agent-toolkit")
