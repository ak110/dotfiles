import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from agent_toolkit._agents_server import plugin_root
from agent_toolkit._common import plugin_roots

from pytools._internal import claude_plugin_references, local_plugin_release

pytestmark = pytest.mark.usefixtures("own_process_tree")

_USE_COPY = """
import pathlib, sys
from agent_toolkit._agents_server import plugin_root
print(plugin_root.resolve_stable_plugin_root(pathlib.Path(sys.argv[1]), independent=True), flush=True)
sys.stdin.read()
"""


def _release(local: Path, name: str) -> Path:
    release = local / local_plugin_release.LOCAL_RELEASES / name
    for plugin in ("agent-toolkit", "agent-basics"):
        manifest = release / plugin / ".claude-plugin/plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"name": plugin, "version": "1.0.0"}), encoding="utf-8")
        guide = release / plugin / "skills/guide.md"
        guide.parent.mkdir()
        guide.write_text(name, encoding="utf-8")
    return release


def _use(executable: Path, root: Path) -> tuple[subprocess.Popen[str], Path]:
    process = subprocess.Popen(  # noqa: S603
        [str(executable), "-c", _USE_COPY, str(root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert process.stdout is not None
    return process, Path(process.stdout.readline().strip())


def _stop(process: subprocess.Popen[str]) -> None:
    process.communicate(timeout=30)


@pytest.mark.parametrize("first_exit", ["service", "agent"])
def test_replaced_release_is_readable_until_the_last_user_of_its_copy_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_exit: str
) -> None:
    local = tmp_path / "marketplace"
    old, current = _release(local, "old"), _release(local, "current")
    claude = tmp_path / "bin/claude"
    claude.parent.mkdir()
    claude.symlink_to(sys.executable)
    scan = claude_plugin_references.scan
    pids: set[int] = set()
    monkeypatch.setattr(claude_plugin_references, "scan", lambda: tuple(item for item in scan() if item.pid in pids))

    def update() -> None:
        local_plugin_release._remove_unused_releases(local, current)

    service, copy = _use(Path(sys.executable), old / "agent-toolkit")
    users = {"service": service}
    try:
        assert copy != old / "agent-toolkit"
        update()
        guided = plugin_roots.sibling_plugin_root("agent-basics", copy)
        assert guided == (old / "agent-basics").resolve()
        users["agent"], shared = _use(claude, copy)
        assert shared == copy
        pids.add(users["agent"].pid)
        update()
        _stop(users.pop(first_exit))
        update()
        update()
        assert (guided / "skills/guide.md").read_text(encoding="utf-8") == "old"
    finally:
        for process in users.values():
            _stop(process)

    update()
    assert not old.exists()
    assert current.is_dir()
    assert copy.is_dir()


def test_replaced_release_is_kept_for_an_agent_running_directly_from_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = tmp_path / "marketplace"
    old, current = _release(local, "old"), _release(local, "current")
    script = old / "agent-toolkit/agent.py"
    script.write_text(
        "import pathlib, sys\nprint('ready', flush=True)\nsys.stdin.read()\n"
        "print(pathlib.Path(__file__).with_name('skills').joinpath('guide.md').read_text(encoding='utf-8'))\n",
        encoding="utf-8",
    )
    scan = claude_plugin_references.scan
    agent = subprocess.Popen(  # noqa: S603
        [sys.executable, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=tmp_path
    )
    monkeypatch.setattr(
        claude_plugin_references, "scan", lambda: tuple(item for item in scan() if any(str(script) in v for v in item.values))
    )
    try:
        assert agent.stdout is not None
        assert agent.stdout.readline().strip() == "ready"
        for _ in range(2):
            local_plugin_release._remove_unused_releases(local, current)
    finally:
        stdout, _ = agent.communicate(timeout=30)

    assert (agent.returncode, stdout.strip()) == (0, "old")
    local_plugin_release._remove_unused_releases(local, current)
    assert not old.exists()


def test_replaced_release_is_kept_while_its_copy_users_are_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local = tmp_path / "marketplace"
    old, current = _release(local, "old"), _release(local, "current")
    monkeypatch.setattr(claude_plugin_references, "scan", tuple)

    def unreadable() -> set[Path]:
        raise PermissionError("使用記録を読めない")

    with monkeypatch.context() as patch:
        patch.setattr(plugin_root.plugin_root_leases, "leased_areas", unreadable)
        local_plugin_release._remove_unused_releases(local, current)
    assert old.is_dir()
    local_plugin_release._remove_unused_releases(local, current)
    assert not old.exists()
