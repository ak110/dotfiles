"""testscopeが記録しないものを記録の実行で`.testscope/`へ残す。  pyfltr: allow-comment

testscopeは子プロセスの依存を、子が`sitecustomize`で読む記録器が終了時に書く記録から得る。
環境変数を引き継いでも、隔離オプション（`-I`・`-S`・`-E`）、別の仮想環境、`atexit`を実行せずに終わった子（シグナルでの停止など）は記録を書かない。
本プラグインは、起動したPythonの子の数だけ記録が届いたことを試験の終わりに確かめ、届かなかった試験と、
シェル・fork・別のプログラムの子を起動した試験を`.testscope/boundary.json`へ残す。Gitの子は本リポジトリのPythonを実行しないため数えない。
testscopeはファイルの内容だけを比べるため、記録時のGitのファイルモードを`.testscope/modes.json`へ残す。
CIの記録の実行は`-p agent_toolkit._testing.impact_boundary`で本プラグインを読み、選定（`scripts/ci_pytest_select.py`）は
境界の試験のファイルを変更があれば常に選び、モードが記録と違えば全件にする。
"""

import collections.abc
import json
import multiprocessing.process
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

BOUNDARY_FILE = pathlib.Path(".testscope") / "boundary.json"
MODES_FILE = pathlib.Path(".testscope") / "modes.json"
_SPAWN_EVENTS = frozenset({"os.system", "os.posix_spawn", "os.spawn", "os.exec", "os.fork", "os.forkpty"})
_UNTRACED_PROGRAMS = frozenset({"git", "git.exe"})
# subprocess.Popenが内部で呼ぶos.posix_spawnは、Popenの監査で判定済みの子である。  pyfltr: allow-comment
_EXECUTE_CHILD = subprocess.Popen.__dict__["_execute_child"].__code__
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


def _program(executable: object, args: object) -> str | None:
    if executable is None and isinstance(args, (list, tuple)) and args:
        executable = args[0]
    elif executable is None:
        executable = args
    return os.fsdecode(executable) if isinstance(executable, (str, bytes, os.PathLike)) else None


def _child_kind(executable: object, args: object, env: object) -> str:
    """子を`git`（数えない）、`python`（記録の到着で確かめる）、`untraced`（境界）に分ける。  pyfltr: allow-comment"""
    environ = os.environ if env is None else env
    program = _program(executable, args)
    if program is None or not isinstance(environ, collections.abc.Mapping):
        return "untraced"
    if os.path.basename(program) in _UNTRACED_PROGRAMS:
        return "git"
    resolved = program if os.path.dirname(program) else _which(program, path=environ.get("PATH"))
    if resolved is None or not os.path.basename(resolved).startswith("python"):
        return "untraced"
    same_environment = os.path.dirname(os.path.abspath(resolved)) == os.path.dirname(os.path.abspath(sys.executable))
    return "python" if same_environment else "untraced"


def _inside_popen() -> bool:
    frame = sys._getframe(2)  # pylint: disable=protected-access
    while frame is not None:
        if frame.f_code is _EXECUTE_CHILD:
            return True
        frame = frame.f_back
    return False


class _BoundaryRecorder:
    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.current: str | None = None
        self.expected = 0
        self.nodes: set[str] = set()
        sys.addaudithook(self._audit)
        start = multiprocessing.process.BaseProcess.start

        def counted_start(process: multiprocessing.process.BaseProcess) -> None:
            if self.current is not None:
                self.expected += 1
            start(process)

        multiprocessing.process.BaseProcess.start = counted_start  # ty: ignore[invalid-assignment]

    def _audit(self, event: str, args: tuple[object, ...]) -> None:
        if self.current is None:
            return
        if event == "subprocess.Popen":
            try:
                kind = _child_kind(args[0], args[1], args[3])
            except Exception:  # noqa: BLE001  # pyfltr: allow-comment 試験が差し替えた関数で判定できない子は、記録が届かない側に数える
                kind = "untraced"
            if kind == "python":
                self.expected += 1
            elif kind == "untraced":
                self.nodes.add(self.current)
        elif event in _SPAWN_EVENTS and not (event == "os.posix_spawn" and _inside_popen()):
            self.nodes.add(self.current)

    @pytest.hookimpl(wrapper=True, trylast=True)
    def pytest_runtest_protocol(self, item: pytest.Item, nextitem: pytest.Item | None) -> object:
        # testscopeの外側の包みが試験ごとの記録先を設定し、内側の本処理の後に子の記録を消す。  pyfltr: allow-comment
        del nextitem
        out = os.environ.get("TESTSCOPE_OUT")
        self.current, self.expected = item.nodeid, 0
        try:
            return (yield)
        finally:
            if self.expected and _recorded_children(out) < self.expected:
                self.nodes.add(item.nodeid)
            self.current = None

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
        (root / BOUNDARY_FILE).write_text(json.dumps(sorted(nodes)), encoding="utf-8")
        modes = git_modes(root)
        if modes is not None:
            (root / MODES_FILE).write_text(json.dumps(modes, sort_keys=True), encoding="utf-8")


def _recorded_children(out: str | None) -> int:
    """testscopeの子の記録器が試験の記録先へ書いた記録の、プロセスの数。  pyfltr: allow-comment"""
    if not out:
        return 0
    try:
        return len({name.split("-", 1)[0] for name in os.listdir(out) if name.endswith(".json")})
    except OSError:
        return 0


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("testscope_record", False):
        config.pluginmanager.register(_BoundaryRecorder(config), "dotfiles-impact-boundary")
