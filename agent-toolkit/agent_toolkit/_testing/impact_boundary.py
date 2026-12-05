"""testscopeの記録が届かない子プロセスを起動した試験を`.testscope/boundary.json`へ残す。  pyfltr: allow-comment

testscopeが子プロセスの実行を記録するのは、環境変数を引き継いだ同じ仮想環境のPythonだけである。
別の仮想環境・明示した環境変数・シェル・forkの子が実行したコードは記録に入らないため、そのコードの変更では試験が選ばれない。
CIの記録の実行は`-p agent_toolkit._testing.impact_boundary`で本プラグインを読み、選定（`scripts/ci_pytest_select.py`）は
ここに残した試験のファイルを、変更があれば常に選ぶ。Gitの子は本リポジトリのPythonを実行しないため数えない。
"""

import collections.abc
import json
import os
import pathlib
import shutil
import sys
import threading

import pytest

BOUNDARY_FILE = pathlib.Path(".testscope") / "boundary.json"
_SPAWN_EVENTS = frozenset({"os.system", "os.posix_spawn", "os.spawn", "os.exec", "os.fork", "os.forkpty"})
_UNTRACED_PROGRAMS = frozenset({"git", "git.exe"})
# 試験がshutil.whichを差し替えても、子の判定は本物で行う。  pyfltr: allow-comment
_which = shutil.which


def load(root: pathlib.Path) -> set[str] | None:
    try:
        nodes = json.loads((root / BOUNDARY_FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(nodes, list) or not all(isinstance(node, str) for node in nodes):
        return None
    return set(nodes)


def _program(executable: object, args: object) -> str | None:
    if executable is None and isinstance(args, (list, tuple)) and args:
        executable = args[0]
    elif executable is None:
        executable = args
    return os.fsdecode(executable) if isinstance(executable, (str, bytes, os.PathLike)) else None


def _traced(boot: str, executable: object, args: object, env: object) -> bool:
    environ = os.environ if env is None else env
    program = _program(executable, args)
    if program is None or not isinstance(environ, collections.abc.Mapping):
        return False
    if os.path.basename(program) in _UNTRACED_PROGRAMS:
        return True
    resolved = program if os.path.dirname(program) else _which(program, path=environ.get("PATH"))
    if resolved is None or not os.path.basename(resolved).startswith("python"):
        return False
    same_environment = os.path.dirname(os.path.abspath(resolved)) == os.path.dirname(os.path.abspath(sys.executable))
    return (
        same_environment and bool(environ.get("TESTSCOPE_OUT")) and boot in str(environ.get("PYTHONPATH", "")).split(os.pathsep)
    )


class _BoundaryRecorder:
    def __init__(self, config: pytest.Config) -> None:
        from testscope import plugin  # noqa: PLC0415  # 記録の実行だけが導入する依存のため、有効時に限って読む

        self.config = config
        self.boot = plugin.BOOT
        self.current: str | None = None
        self.nodes: set[str] = set()
        # subprocess.Popenは判定の後に同じthreadでos.posix_spawnを呼ぶことがあり、それを二重に数えない。  pyfltr: allow-comment
        self.popen = threading.local()
        sys.addaudithook(self._audit)

    def _audit(self, event: str, args: tuple[object, ...]) -> None:
        if self.current is None:
            return
        if event == "subprocess.Popen":
            self.popen.spawning = True
            try:
                traced = _traced(self.boot, args[0], args[1], args[3])
            except Exception:  # noqa: BLE001  # pyfltr: allow-comment 試験が差し替えた関数で判定できない子は、記録が届かない側に数える
                traced = False
            if not traced:
                self.nodes.add(self.current)
        elif event == "os.posix_spawn" and getattr(self.popen, "spawning", False):
            self.popen.spawning = False
        elif event in _SPAWN_EVENTS:
            self.nodes.add(self.current)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item, nextitem: pytest.Item | None) -> object:
        del nextitem
        self.current = item.nodeid
        try:
            return (yield)
        finally:
            self.current = None

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        directory = session.config.rootpath / BOUNDARY_FILE.parent
        directory.mkdir(parents=True, exist_ok=True)
        worker = getattr(self.config, "workerinput", {}).get("workerid")
        if worker:
            (directory / f"boundary-{worker}.json").write_text(json.dumps(sorted(self.nodes)), encoding="utf-8")
            return
        nodes = set(self.nodes)
        for part in sorted(directory.glob("boundary-*.json")):
            nodes.update(json.loads(part.read_text(encoding="utf-8")))
            part.unlink()
        (session.config.rootpath / BOUNDARY_FILE).write_text(json.dumps(sorted(nodes)), encoding="utf-8")


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("testscope_record", False):
        config.pluginmanager.register(_BoundaryRecorder(config), "dotfiles-impact-boundary")
