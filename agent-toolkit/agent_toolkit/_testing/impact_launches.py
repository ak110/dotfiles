"""記録の実行で、各プロセスが起動した子を記録の届き方で分け、試験ごとの起動記録へ書く。  pyfltr: allow-comment

試験を実行するpytestと、`impact_boot/sitecustomize.py`で本モジュールを読んだ子孫の各Pythonは、
起動のたびに`<起動記録>/<自分のPID>`へ1行を追記する。子孫は読み込んだ時点で`tracked`を書く。
`python <PID>`はtestscopeの記録と起動記録で確かめる子、`untraced`は記録の届かない起動である。
試験の終わりに`impact_boundary`がpytestから子孫をたどって照合する。
"""

import collections.abc
import importlib.util
import multiprocessing.process
import os
import shutil
import subprocess
import sys
import threading

ENVIRON = "DOTFILES_IMPACT_LAUNCHES"
BOOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "impact_boot")
TRACKED = "tracked"
UNTRACED = "untraced"
PYTHON = "python"
_SPAWN_EVENTS = frozenset({"os.system", "os.posix_spawn", "os.spawn", "os.exec", "os.fork", "os.forkpty"})
_UNTRACED_PROGRAMS = frozenset({"git", "git.exe"})
# 子のsitecustomize（記録器）を読ませない、またはPYTHONPATHを無視させるオプション。  pyfltr: allow-comment
_ISOLATING_FLAGS = frozenset("ISE")
_FLAGS_WITH_VALUE = frozenset("WX")
# subprocess.Popenが内部で呼ぶos.posix_spawnは、Popenの監査で判定済みの子である。  pyfltr: allow-comment
_EXECUTE_CHILD = subprocess.Popen.__dict__["_execute_child"].__code__
# 試験がshutil.whichを差し替えても、子の判定は本物で行う。  pyfltr: allow-comment
_which = shutil.which


def testscope_boot() -> str | None:
    """testscopeが子に読ませる`sitecustomize`のディレクトリ。testscopeが無ければNone。  pyfltr: allow-comment"""
    spec = importlib.util.find_spec("testscope")
    if spec is None or not spec.submodule_search_locations:
        return None
    return os.path.join(list(spec.submodule_search_locations)[0], "_boot")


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


def child_kind(executable: object, args: object, env: object) -> str:
    """子を`git`（数えない）、`python`（記録で確かめる）、`untraced`（境界）に分ける。  pyfltr: allow-comment"""
    environ = os.environ if env is None else env
    program = _program(executable, args)
    if program is None or not isinstance(environ, collections.abc.Mapping):
        return UNTRACED
    if os.path.basename(program) in _UNTRACED_PROGRAMS:
        return "git"
    resolved = program if os.path.dirname(program) else _which(program, path=environ.get("PATH"))
    if resolved is None or not os.path.basename(resolved).startswith("python"):
        return UNTRACED
    same_environment = os.path.dirname(os.path.abspath(resolved)) == os.path.dirname(os.path.abspath(sys.executable))
    paths = str(environ.get("PYTHONPATH", "")).split(os.pathsep)
    recording = bool(environ.get("TESTSCOPE_OUT")) and bool(environ.get(ENVIRON))
    recording = recording and BOOT in paths and testscope_boot() in paths
    return PYTHON if same_environment and recording and not _isolated(args) else UNTRACED


def _inside_popen() -> bool:
    frame = sys._getframe(2)  # pylint: disable=protected-access
    while frame is not None:
        if frame.f_code is _EXECUTE_CHILD:
            return True
        frame = frame.f_back
    return False


class Tracker:
    """起動を監査で分け、`directory()`が返す起動記録へ書く。Noneを返す間は書かない。  pyfltr: allow-comment"""

    def __init__(self, directory: collections.abc.Callable[[], str | None]) -> None:
        self.directory = directory
        # 起動記録へ書けなかった起動がある。pytestは試験ごとに戻し、立っていれば試験を境界に入れる。  pyfltr: allow-comment
        self.failed = False
        # 監査で`python`と判定した子のPIDを、同じthreadの_execute_childが返した後に得る。  pyfltr: allow-comment
        self.launch = threading.local()
        sys.addaudithook(self._audit)
        start = multiprocessing.process.BaseProcess.start
        execute_child = subprocess.Popen._execute_child  # ty: ignore[missing-attribute]  # pylint: disable=protected-access

        def bounded_start(process: multiprocessing.process.BaseProcess) -> None:
            self.write(UNTRACED)
            start(process)

        def tracked_execute_child(popen: subprocess.Popen, *args: object, **kwargs: object) -> None:
            self.launch.python = False
            execute_child(popen, *args, **kwargs)
            if self.launch.python:
                self.write(f"{PYTHON} {popen.pid}")

        multiprocessing.process.BaseProcess.start = bounded_start  # ty: ignore[invalid-assignment]
        subprocess.Popen._execute_child = tracked_execute_child  # ty: ignore[missing-attribute]  # pylint: disable=protected-access

    def write(self, line: str) -> None:
        directory = self.directory()
        if directory is None:
            return
        try:
            with open(os.path.join(directory, str(os.getpid())), "a", encoding="utf-8") as stream:
                stream.write(line + "\n")
        except OSError:
            self.failed = True

    def _audit(self, event: str, args: tuple[object, ...]) -> None:
        if event == "subprocess.Popen":
            try:
                kind = child_kind(args[0], args[1], args[3])
            except Exception:  # noqa: BLE001  # pyfltr: allow-comment 試験が差し替えた関数で判定できない子は、記録が届かない側に数える
                kind = UNTRACED
            if kind == PYTHON:
                self.launch.python = True
            elif kind == UNTRACED:
                self.write(UNTRACED)
        elif event in _SPAWN_EVENTS and not (event == "os.posix_spawn" and _inside_popen()):
            self.write(UNTRACED)


def start_descendant(directory: str) -> None:
    """子孫のPythonが起動時に呼ぶ。`tracked`を書き、以後の起動を同じ起動記録へ書く。  pyfltr: allow-comment"""
    tracker = Tracker(lambda: directory)
    tracker.write(TRACKED)
