"""testscopeが記録しないものを記録の実行で`.testscope/`へ残す。  pyfltr: allow-comment

testscopeは子プロセスの依存を、子が`sitecustomize`で読む記録器が終了時に書く記録から得る。
環境変数を引き継いでも、隔離オプション（`-I`・`-S`・`-E`）、別の仮想環境、`atexit`を実行せずに終わった子（シグナルでの停止など）は記録を書かない。
本プラグインは試験ごとの起動記録（`impact_launches`）を子孫へ環境変数で引き継ぎ、pytestと子孫の各Pythonに自分の起動を書かせる。
試験の終わりにpytestから子孫をたどり、記録できない起動（記録の環境変数を外した、隔離オプション、別の仮想環境、multiprocessing、
シェル・fork・別のプログラム）があるか、たどれたPythonの子孫に起動記録かtestscopeの記録がなければ、その試験を
`.testscope/boundary.json`へ残す。Gitの子は本リポジトリのPythonを実行しないため数えない。
testscopeはファイルの内容だけを比べるため、記録時のGitのファイルモードを`.testscope/modes.json`へ残す。
CIの記録の実行は`-p agent_toolkit._testing.impact_boundary`で本プラグインを読み、選定（`scripts/ci_pytest_select.py`）は
境界の試験のファイルを変更があれば常に選び、モードが記録と違えば全件にする。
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
# 境界の記録方式の版。版の違う記録（子孫をたどらない旧方式など）は読まず、選定を全件の記録に戻す。  pyfltr: allow-comment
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
    """Gitのインデックスにある各ファイルのモードを返す。読めなければNone。  pyfltr: allow-comment"""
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
        # testscopeの外側の包みが試験ごとの記録先を設定し、内側の本処理の後に子の記録を消す。  pyfltr: allow-comment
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
    """testscopeの子の記録器が試験の記録先へ`<PID>-<id>.json`として書いた記録のPID。  pyfltr: allow-comment"""
    if not out:
        return set()
    try:
        names = os.listdir(out)
    except OSError:
        return set()
    return {int(pid) for name in names if name.endswith(".json") and (pid := name.split("-", 1)[0]).isdigit()}


def _descendants_recorded(launches: pathlib.Path, recorded: set[int]) -> bool:
    """pytestから子孫をたどり、すべてに起動記録とtestscopeの記録があり、記録の届かない起動がないか。  pyfltr: allow-comment"""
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
