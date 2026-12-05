"""testscopeが記録しないものを記録の実行で`.testscope/`へ残す。  pyfltr: allow-comment

testscopeは子プロセスの依存を、子が`sitecustomize`で読む記録器が終了時に書く記録から得る。
環境変数を引き継いでも、隔離オプション（`-I`・`-S`・`-E`）、別の仮想環境、`atexit`を実行せずに終わった子（シグナルでの停止など）は記録を書かない。
本プラグインは、記録できないと起動時に分かる子（記録の環境変数を外した、隔離オプション、別の仮想環境、multiprocessing、
シェル・fork・別のプログラム）を起動した試験と、起動したPythonの子のPIDの記録が試験の終わりに無い試験を
`.testscope/boundary.json`へ残す。Gitの子は本リポジトリのPythonを実行しないため数えない。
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
import threading

import pytest

BOUNDARY_FILE = pathlib.Path(".testscope") / "boundary.json"
MODES_FILE = pathlib.Path(".testscope") / "modes.json"
_SPAWN_EVENTS = frozenset({"os.system", "os.posix_spawn", "os.spawn", "os.exec", "os.fork", "os.forkpty"})
_UNTRACED_PROGRAMS = frozenset({"git", "git.exe"})
# 子のsitecustomize（testscopeの記録器）を読ませない、またはPYTHONPATHを無視させるオプション。  pyfltr: allow-comment
_ISOLATING_FLAGS = frozenset("ISE")
_FLAGS_WITH_VALUE = frozenset("WX")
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


def _isolated(args: object) -> bool:
    """Pythonのオプションに記録器を読ませないものがあるか。引数を解釈できなければTrue。  pyfltr: allow-comment"""
    if not isinstance(args, (list, tuple)):
        return True
    options = iter(os.fsdecode(arg) if isinstance(arg, (str, bytes, os.PathLike)) else "" for arg in args[1:])
    for option in options:
        if option == "--" or not option.startswith("-") or option in ("-", "-c", "-m"):
            return False
        letters = option[1:]
        if option.startswith("--") or not letters.isalpha():
            continue
        for index, letter in enumerate(letters):
            if letter in _ISOLATING_FLAGS:
                return True
            if letter in "cm":
                return False
            if letter in _FLAGS_WITH_VALUE:
                if index == len(letters) - 1:
                    next(options, None)
                break
    return False


def _child_kind(boot: str, executable: object, args: object, env: object) -> str:
    """子を`git`（数えない）、`python`（PIDの記録で確かめる）、`untraced`（境界）に分ける。  pyfltr: allow-comment"""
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
    recording = bool(environ.get("TESTSCOPE_OUT")) and boot in str(environ.get("PYTHONPATH", "")).split(os.pathsep)
    return "python" if same_environment and recording and not _isolated(args) else "untraced"


def _inside_popen() -> bool:
    frame = sys._getframe(2)  # pylint: disable=protected-access
    while frame is not None:
        if frame.f_code is _EXECUTE_CHILD:
            return True
        frame = frame.f_back
    return False


class _BoundaryRecorder:
    def __init__(self, config: pytest.Config) -> None:
        from testscope import plugin  # noqa: PLC0415  # 記録の実行だけが導入する依存のため、有効時に限って読む

        self.config = config
        self.boot = plugin.BOOT
        self.current: str | None = None
        self.python_children: set[int] = set()
        self.nodes: set[str] = set()
        # 監査で`python`と判定した子のPIDを、同じthreadの_execute_childが返した後に得る。  pyfltr: allow-comment
        self.launch = threading.local()
        sys.addaudithook(self._audit)
        start = multiprocessing.process.BaseProcess.start
        execute_child = subprocess.Popen._execute_child  # ty: ignore[missing-attribute]  # pylint: disable=protected-access

        def bounded_start(process: multiprocessing.process.BaseProcess) -> None:
            if self.current is not None:
                self.nodes.add(self.current)
            start(process)

        def tracked_execute_child(popen: subprocess.Popen, *args: object, **kwargs: object) -> None:
            self.launch.python = False
            execute_child(popen, *args, **kwargs)
            if self.launch.python and self.current is not None:
                self.python_children.add(popen.pid)

        multiprocessing.process.BaseProcess.start = bounded_start  # ty: ignore[invalid-assignment]
        subprocess.Popen._execute_child = tracked_execute_child  # ty: ignore[missing-attribute]  # pylint: disable=protected-access

    def _audit(self, event: str, args: tuple[object, ...]) -> None:
        if self.current is None:
            return
        if event == "subprocess.Popen":
            try:
                kind = _child_kind(self.boot, args[0], args[1], args[3])
            except Exception:  # noqa: BLE001  # pyfltr: allow-comment 試験が差し替えた関数で判定できない子は、記録が届かない側に数える
                kind = "untraced"
            if kind == "python":
                self.launch.python = True
            elif kind == "untraced":
                self.nodes.add(self.current)
        elif event in _SPAWN_EVENTS and not (event == "os.posix_spawn" and _inside_popen()):
            self.nodes.add(self.current)

    @pytest.hookimpl(wrapper=True, trylast=True)
    def pytest_runtest_protocol(self, item: pytest.Item, nextitem: pytest.Item | None) -> object:
        # testscopeの外側の包みが試験ごとの記録先を設定し、内側の本処理の後に子の記録を消す。  pyfltr: allow-comment
        del nextitem
        out = os.environ.get("TESTSCOPE_OUT")
        self.current, self.python_children = item.nodeid, set()
        try:
            return (yield)
        finally:
            if not self.python_children <= _recorded_pids(out):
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


def _recorded_pids(out: str | None) -> set[int]:
    """testscopeの子の記録器が試験の記録先へ`<PID>-<id>.json`として書いた記録のPID。  pyfltr: allow-comment"""
    if not out:
        return set()
    try:
        names = os.listdir(out)
    except OSError:
        return set()
    return {int(pid) for name in names if name.endswith(".json") and (pid := name.split("-", 1)[0]).isdigit()}


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("testscope_record", False):
        config.pluginmanager.register(_BoundaryRecorder(config), "dotfiles-impact-boundary")
