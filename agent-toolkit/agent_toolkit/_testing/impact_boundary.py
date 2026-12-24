"""環境変数を引き継いでも、隔離オプション（`-I`・`-S`・`-E`）、別の仮想環境、`atexit`を実行せずに終わった子（シグナルで
の停止など）は記録を書かない。 pyfltr: allow-comment(外部制約)
"""

import json
import os
import pathlib
import shutil
import subprocess
import tempfile

import pytest

from agent_toolkit._testing import impact_launches

BOUNDARY_FILE = pathlib.Path(".testscope") / "boundary.json"
MODES_FILE = pathlib.Path(".testscope") / "modes.json"
BOUNDARY_VERSION = 2


def load(root: pathlib.Path) -> set[str] | None:
    try:
        record = json.loads((root / BOUNDARY_FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(record, dict) or record.get("version") != BOUNDARY_VERSION:
        return None
    nodes = record.get("nodes")
    if not isinstance(nodes, list) or not all(isinstance(node, str) for node in nodes):
        return None
    return set(nodes)


def git_modes(root: pathlib.Path) -> dict[str, str] | None:
    completed = subprocess.run(["git", "ls-files", "-s", "-z"], cwd=root, capture_output=True, check=False)
    if completed.returncode != 0:
        return None
    modes = {}
    for entry in completed.stdout.split(b"\0"):
        if entry:
            info, _, path = entry.partition(b"\t")
            modes[os.fsdecode(path)] = info.split()[0].decode()
    return modes


def load_modes(root: pathlib.Path) -> dict[str, str] | None:
    try:
        modes = json.loads((root / MODES_FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(modes, dict) or not all(isinstance(mode, str) for mode in modes.values()):
        return None
    return modes


class _BoundaryRecorder:
    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.nodes: set[str] = set()
        self.launches: str | None = None
        self.tracker = impact_launches.Tracker(lambda: self.launches)

    @pytest.hookimpl(wrapper=True, trylast=True)
    def pytest_runtest_protocol(self, item: pytest.Item, nextitem: pytest.Item | None) -> object:
        del nextitem
        out = os.environ.get("TESTSCOPE_OUT")
        saved = {key: os.environ.get(key) for key in (impact_launches.ENVIRON, "PYTHONPATH")}
        self.launches, self.tracker.failed = tempfile.mkdtemp(prefix="impact-launches-"), False
        os.environ[impact_launches.ENVIRON] = self.launches
        os.environ["PYTHONPATH"] = os.pathsep.join([impact_launches.BOOT, *filter(None, [saved["PYTHONPATH"]])])
        try:
            return (yield)
        finally:
            launches, self.launches = pathlib.Path(self.launches), None
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            if self.tracker.failed or not _descendants_recorded(launches, _recorded_pids(out)):
                self.nodes.add(item.nodeid)
            shutil.rmtree(launches, ignore_errors=True)

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        root = session.config.rootpath
        directory = root / BOUNDARY_FILE.parent
        directory.mkdir(parents=True, exist_ok=True)
        worker = getattr(self.config, "workerinput", {}).get("workerid")
        if worker:
            (directory / f"boundary-{worker}.json").write_text(json.dumps(sorted(self.nodes)), encoding="utf-8")
            return
        nodes = set(self.nodes)
        for part in sorted(directory.glob("boundary-*.json")):
            nodes.update(json.loads(part.read_text(encoding="utf-8")))
            part.unlink()
        record = {"version": BOUNDARY_VERSION, "nodes": sorted(nodes)}
        (root / BOUNDARY_FILE).write_text(json.dumps(record), encoding="utf-8")
        modes = git_modes(root)
        if modes is not None:
            (root / MODES_FILE).write_text(json.dumps(modes, sort_keys=True), encoding="utf-8")


def _recorded_pids(out: str | None) -> set[int]:
    if not out:
        return set()
    try:
        names = os.listdir(out)
    except OSError:
        return set()
    return {int(pid) for name in names if name.endswith(".json") and (pid := name.split("-", 1)[0]).isdigit()}


def _descendants_recorded(launches: pathlib.Path, recorded: set[int]) -> bool:
    root = os.getpid()
    pending, seen = [root], set()
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        try:
            lines = (launches / str(pid)).read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        if pid != root and (pid not in recorded or lines[:1] != [impact_launches.TRACKED]):
            return False
        for line in lines:
            kind, _, child = line.partition(" ")
            if kind == impact_launches.UNTRACED:
                return False
            if kind == impact_launches.PYTHON:
                pending.append(int(child))
    return True


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("testscope_record", False):
        config.pluginmanager.register(_BoundaryRecorder(config), "dotfiles-impact-boundary")
