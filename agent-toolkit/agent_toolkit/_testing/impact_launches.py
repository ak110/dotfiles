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
_ISOLATING_FLAGS = frozenset("ISE")
_FLAGS_WITH_VALUE = frozenset("WX")
_EXECUTE_CHILD = subprocess.Popen.__dict__["_execute_child"].__code__
_which = shutil.which


def testscope_boot() -> str | None:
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
    frame = sys._getframe(2)
    while frame is not None:
        if frame.f_code is _EXECUTE_CHILD:
            return True
        frame = frame.f_back
    return False


class Tracker:
    def __init__(self, directory: collections.abc.Callable[[], str | None]) -> None:
        self.directory = directory
        self.failed = False
        self.launch = threading.local()
        sys.addaudithook(self._audit)
        start = multiprocessing.process.BaseProcess.start
        execute_child = subprocess.Popen._execute_child  # ty: ignore[missing-attribute]

        def bounded_start(process: multiprocessing.process.BaseProcess) -> None:
            self.write(UNTRACED)
            start(process)

        def tracked_execute_child(popen: subprocess.Popen, *args: object, **kwargs: object) -> None:
            self.launch.python = False
            execute_child(popen, *args, **kwargs)
            if self.launch.python:
                self.write(f"{PYTHON} {popen.pid}")

        multiprocessing.process.BaseProcess.start = bounded_start  # ty: ignore[invalid-assignment]
        subprocess.Popen._execute_child = tracked_execute_child  # ty: ignore[missing-attribute]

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
            except Exception:  # noqa: BLE001 試験が差し替えた関数で判定できない子は、記録が届かない側に数える
                kind = UNTRACED
            if kind == PYTHON:
                self.launch.python = True
            elif kind == UNTRACED:
                self.write(UNTRACED)
        elif event in _SPAWN_EVENTS and not (event == "os.posix_spawn" and _inside_popen()):
            self.write(UNTRACED)


def start_descendant(directory: str) -> None:
    tracker = Tracker(lambda: directory)
    tracker.write(TRACKED)
