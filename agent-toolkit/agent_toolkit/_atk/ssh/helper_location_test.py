from __future__ import annotations

import base64
import contextlib
import json
import os
import pathlib
import subprocess
import sys
import typing
from collections.abc import Generator

import psutil
import pytest

from agent_toolkit._atk.ssh import remote
from agent_toolkit._common import process_tree
from agent_toolkit._testing import distribution_files

pytestmark = pytest.mark.real_host

_PLANS = "atk_serve_plans_remote_helper.py"
_SESSIONS = "atk_serve_sessions_remote_helper.py"
_HELPERS = pytest.mark.parametrize("helper", [_PLANS, _SESSIONS])


def _environment(home: pathlib.Path) -> dict[str, str]:
    kept = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "CODEX_HOME", "CLAUDE_CONFIG_DIR"}}
    return {**kept, "HOME": str(home), "USERPROFILE": str(home), "PYTHONDONTWRITEBYTECODE": "1"}


def _write_stub_helper(plugin_root: pathlib.Path, helper: str) -> None:
    path = plugin_root / "scripts" / helper
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("import os\nprint(__file__)\nprint(os.getcwd())\n", encoding="utf-8")


def _launched(home: pathlib.Path, helper: str) -> tuple[pathlib.Path, pathlib.Path]:
    result = process_tree.run_with_timeout(
        [sys.executable, "-B", "-c", remote.remote_bootstrap(helper)],
        cwd=home,
        env=_environment(home),
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    file, directory = result.stdout.splitlines()
    return pathlib.Path(file), pathlib.Path(directory)


@_HELPERS
def test_helper_is_launched_from_the_published_distribution(tmp_path: pathlib.Path, helper: str) -> None:
    dotfiles = distribution_files.dotfiles(tmp_path)
    for root in (dotfiles / "agent-toolkit", *(distribution_files.release(dotfiles, name) for name in ("a", "b"))):
        _write_stub_helper(root, helper)

    for name in ("a", "b"):
        distribution_files.publish(dotfiles, name)
        release = distribution_files.release(dotfiles, name)
        assert _launched(tmp_path, helper) == (release / "scripts" / helper, release)


@_HELPERS
@pytest.mark.parametrize("catalog", [None, "{", "[]", '{"plugins": []}', "published"])
def test_helper_is_launched_from_the_checkout_without_a_usable_distribution(
    tmp_path: pathlib.Path, helper: str, catalog: str | None
) -> None:
    dotfiles = tmp_path / "dotfiles"
    _write_stub_helper(dotfiles / "agent-toolkit", helper)
    if catalog is not None:
        distribution_files.publish(dotfiles, "without-helper")
    if catalog not in (None, "published"):
        (dotfiles / ".local-plugin-marketplace" / ".claude-plugin" / "marketplace.json").write_text(catalog, encoding="utf-8")

    assert _launched(tmp_path, helper) == (dotfiles / "agent-toolkit" / "scripts" / helper, tmp_path)


class _Resident:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self._process = process
        self.system = psutil.Process(process.pid)

    def receive(self, kind: str) -> dict[str, typing.Any]:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            message = json.loads(line)
            if message["type"] == kind:
                return message
        raise AssertionError(f"{kind}を返さずに終わった")

    def request(self, op: str, **args: object) -> dict[str, typing.Any]:
        assert self._process.stdin is not None
        self._process.stdin.write(json.dumps({"id": 1, "op": op, **args}) + "\n")
        self._process.stdin.flush()
        return self.receive("response")


@contextlib.contextmanager
def _resident(home: pathlib.Path, helper: str) -> Generator[_Resident]:
    with process_tree.process_scope(
        [sys.executable, "-B", "-c", remote.remote_bootstrap(helper), "serve"],
        cwd=home,
        env=_environment(home),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        start_new_session=True,
    ) as process:
        yield _Resident(process)


def _encoded(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


@pytest.fixture(name="home")
def _home(tmp_path: pathlib.Path) -> pathlib.Path:
    dotfiles = tmp_path / "dotfiles"
    distribution_files.copy_plugin(dotfiles / "agent-toolkit")
    distribution_files.copy_plugin(distribution_files.release(dotfiles, "a"))
    distribution_files.publish(dotfiles, "a")
    return tmp_path


def test_a_resident_sessions_helper_keeps_its_version_while_the_checkout_changes(home: pathlib.Path) -> None:
    record = home / ".claude" / "projects" / "proj" / "11111111-1111-4111-8111-111111111111.jsonl"
    record.parent.mkdir(parents=True)
    entry = {"type": "user", "timestamp": "2026-09-01T00:00:00Z", "message": {"content": "やあ"}}
    record.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    dotfiles = home / "dotfiles"
    with _resident(home, _SESSIONS) as helper:
        helper.receive("ready")
        assert pathlib.Path(helper.system.cwd()) == distribution_files.release(dotfiles, "a")

        distribution_files.replace_code_with_raising(dotfiles / "agent-toolkit")

        for op in ("agents-list", "process-loop-running", "process-loop-reports", "process-loop-directives", "list"):
            assert (response := helper.request(op))["ok"], response
        assert (response := helper.request("process-loop-transcript", limit=10))["ok"], response
        assert (response := helper.request("read", path=_encoded(str(record))))["ok"], response
        assert helper.request("search", query=_encoded("やあ"))["paths"] == [str(record)]


def test_a_resident_plans_helper_keeps_its_version_while_the_checkout_changes(home: pathlib.Path) -> None:
    plan = home / ".claude" / "plans" / "plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# 計画\n", encoding="utf-8")
    dotfiles = home / "dotfiles"
    with _resident(home, _PLANS) as helper:
        assert [entry["path"] for entry in helper.receive("snapshot")["entries"]] == ["plan.md"]
        assert pathlib.Path(helper.system.cwd()) == distribution_files.release(dotfiles, "a")

        distribution_files.replace_code_with_raising(dotfiles / "agent-toolkit")

        assert (response := helper.request("read", path=_encoded("plan.md")))["ok"], response
        assert (response := helper.request("search", query=_encoded("計画")))["ok"], response
