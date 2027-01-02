from __future__ import annotations

import contextlib
import ctypes
import dataclasses
import functools
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time
from collections.abc import Generator, Mapping, Sequence
from typing import Any
from unittest import mock

import psutil

from agent_toolkit._common import process_tree, windows_job

COUNT_KEYS = ("open", "open_import", "open_proc", "list", "list_import", "list_proc", "list_entries", "spawn")

_ENVIRONMENT_KEYS = ("open_import", "list_import")

PROBE_DIR_ENV = "AGENT_TOOLKIT_WORK_PROBE_DIR"

_SITECUSTOMIZE = """
import os as _os

if _os.environ.get("{env}"):
    import atexit as _atexit
    import json as _json
    import sys as _sys
    import time as _time

    _counts = {{
        "open": 0,
        "open_import": 0,
        "open_proc": 0,
        "list": 0,
        "list_import": 0,
        "list_proc": 0,
        "list_entries": 0,
        "spawn": 0,
    }}
    _inside = []
    _directory = _os.environ["{env}"]
    _started = _time.perf_counter()

    def _from_import():
        try:
            name = _sys._getframe(2).f_code.co_filename.replace("\\\\", "/")
            return name.startswith("<frozen importlib") or "/importlib/metadata/" in name
        except ValueError:
            return False

    def _proc_kind(value):
        try:
            text = _os.fsdecode(value) if isinstance(value, (str, bytes)) else ""
        except Exception:
            return None
        if text != "/proc" and not text.startswith("/proc/"):
            return None
        for prefix in ("/proc/%d" % _os.getpid(), "/proc/self", "/proc/thread-self"):
            if text == prefix or text.startswith(prefix + "/"):
                return "self"
        return "host"

    def _flush():
        path = _os.path.join(_directory, "%d-%d.json" % (_os.getpid(), _time.monotonic_ns()))
        with open(path, "w", encoding="utf-8") as handle:
            _json.dump(dict(_counts, seconds=_time.perf_counter() - _started, argv=_sys.argv[:4]), handle)

    def _hook(event, args):
        if _inside:
            return
        if event == "open":
            kind = _proc_kind(args[0]) if args else None
            if kind == "host":
                _counts["open_proc"] += 1
            elif kind is None:
                _counts["open_import" if _from_import() else "open"] += 1
        elif event in ("os.listdir", "os.scandir"):
            if _inside:
                return
            target = args[0] if args else "."
            kind = _proc_kind(target)
            if kind == "self":
                return
            if kind == "host":
                _counts["list"] += 1
                _counts["list_proc"] += 1
            elif _from_import():
                _counts["list_import"] += 1
            else:
                _counts["list"] += 1
                if isinstance(target, (str, bytes, _os.PathLike)):
                    _inside.append(True)
                    try:
                        _counts["list_entries"] += len(_os.listdir(target))
                    except OSError:
                        pass
                    finally:
                        _inside.pop()
        elif event in ("subprocess.Popen", "os.posix_spawn", "os.fork", "os.system", "os.spawn", "os.startfile"):
            _counts["spawn"] += 1
        elif event == "os.exec":
            _counts["spawn"] += 1
            _flush_once()

    _flushed = []

    def _flush_once():
        if not _flushed:
            _flushed.append(True)
            _flush()

    def _reset_in_child():
        # フォークした子は親の計数をコピーして持つため、子の仕事だけを数え直す。
        global _started
        for _key in _counts:
            _counts[_key] = 0
        _flushed.clear()
        _started = _time.perf_counter()

    _sys.addaudithook(_hook)
    _atexit.register(_flush_once)
    _os.register_at_fork(after_in_child=_reset_in_child)
"""


@dataclasses.dataclass(frozen=True)
class Work:
    open: int
    open_import: int
    open_proc: int
    list: int
    list_import: int
    list_proc: int
    list_entries: int
    spawn: int
    processes: int
    seconds: float

    def counts(self) -> dict[str, int]:
        return {key: getattr(self, key) for key in (*COUNT_KEYS, "processes")}


class MissingMeasurement(AssertionError):
    pass


def _sitecustomize(directory: pathlib.Path) -> pathlib.Path:
    folder = directory / "probe-site"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "sitecustomize.py").write_text(_SITECUSTOMIZE.format(env=PROBE_DIR_ENV), encoding="utf-8")
    return folder


_PR_SET_CHILD_SUBREAPER = 36
_PR_GET_CHILD_SUBREAPER = 37


@contextlib.contextmanager
def _adopting_orphans() -> Generator[None]:
    libc = ctypes.CDLL(None, use_errno=True)
    previous = ctypes.c_int()
    if libc.prctl(_PR_GET_CHILD_SUBREAPER, ctypes.byref(previous), 0, 0, 0) or libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "親を失った子孫を引き取る設定にできない")
    before = set(process_tree.collect_descendants(os.getpid()))
    try:
        yield
    finally:
        try:
            while left := [child for child in process_tree.collect_descendants(os.getpid()) if child not in before]:
                for child in left:
                    with contextlib.suppress(psutil.NoSuchProcess):
                        child.kill()
                for child in left:
                    # 孫は、親が終わった次の周回で自分の子になってから回収する。 pyfltr: allow-comment(判断の理由)
                    with contextlib.suppress(ChildProcessError):
                        os.waitpid(child.pid, 0)
        finally:
            libc.prctl(_PR_SET_CHILD_SUBREAPER, previous.value, 0, 0, 0)


def run_and_stop_detached(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: pathlib.Path,
    stdin: str = "",
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """製品が切り離して始めたプロセスは、計測の後も一時領域へ書き続け、pytestの終了時の回収を失敗させる。
    pyfltr: allow-comment(判断の理由)
    """
    if sys.platform == "win32":
        with windows_job.WindowsJob(allow_breakaway=False) as job:
            pipe = subprocess.PIPE
            with windows_job.start_owned_process(
                argv, job=job, cwd=cwd, env=env, stdin=pipe, stdout=pipe, stderr=pipe
            ) as process:
                try:
                    stdout, stderr = process.communicate(stdin.encode(), timeout=timeout)
                finally:
                    job.terminate()
        return subprocess.CompletedProcess(
            argv, process.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")
        )
    with _adopting_orphans() if sys.platform == "linux" else contextlib.nullcontext():
        return subprocess.run(  # noqa: S603
            argv,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=cwd,
            check=False,
            timeout=timeout,
        )


def run(
    argv: Sequence[str],
    *,
    workdir: pathlib.Path,
    env: Mapping[str, str],
    cwd: pathlib.Path,
    stdin: str = "",
    timeout: float = 120,
    expect_returncode: int | None = 0,
) -> Work:
    output = workdir / f"probe-{time.monotonic_ns()}"
    output.mkdir(parents=True)
    site = _sitecustomize(workdir)
    environment = dict(env)
    environment[PROBE_DIR_ENV] = str(output)
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, [str(site), environment.get("PYTHONPATH", "")]))
    started = time.perf_counter()
    result = run_and_stop_detached(list(argv), env=environment, cwd=cwd, stdin=stdin, timeout=timeout)
    seconds = time.perf_counter() - started
    if expect_returncode is not None and result.returncode != expect_returncode:
        raise MissingMeasurement(
            f"入口が終了コード{result.returncode}で終わった: {list(argv)[:4]}\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}"
        )
    records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(output.glob("*.json"))]
    if not records:
        raise MissingMeasurement(f"入口のプロセスが数えた結果を残さなかった: {list(argv)[:4]}")
    total = {key: sum(int(record[key]) for record in records) for key in COUNT_KEYS}
    return Work(**total, processes=len(records), seconds=seconds)


@contextlib.contextmanager
def counting_queries() -> Generator[dict[str, int]]:
    counts = {"sql": 0, "sql_rows": 0, "sql_search_bytes": 0}

    class Cursor(sqlite3.Cursor):
        def execute(self, *args: Any) -> Cursor:
            counts["sql"] += 1
            super().execute(*args)
            return self

        def __next__(self) -> Any:
            row = super().__next__()
            counts["sql_rows"] += 1
            return row

        def fetchone(self) -> Any:
            row = super().fetchone()
            counts["sql_rows"] += row is not None
            return row

        def fetchmany(self, *args: Any, **kwargs: Any) -> list[Any]:
            rows = super().fetchmany(*args, **kwargs)
            counts["sql_rows"] += len(rows)
            return rows

        def fetchall(self) -> list[Any]:
            rows = super().fetchall()
            counts["sql_rows"] += len(rows)
            return rows

    def measured(sql: str, value: str | bytes | None, key: str) -> Any:
        if isinstance(value, str):
            counts["sql_search_bytes"] += len(value.encode())
        elif isinstance(value, bytes):
            counts["sql_search_bytes"] += len(value)
        return native.execute(sql, (value, key)).fetchone()[0]

    class Connection(sqlite3.Connection):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.create_function("instr", 2, functools.partial(measured, "SELECT instr(?,?)"), deterministic=True)
            self.create_function("json_extract", 2, functools.partial(measured, "SELECT json_extract(?,?)"), deterministic=True)

        def cursor(self, factory: Any = None) -> Any:
            return super().cursor(factory or Cursor)

        def execute(self, *args: Any) -> Any:
            return self.cursor().execute(*args)

    with (
        contextlib.closing(sqlite3.connect(":memory:")) as native,
        mock.patch.object(sqlite3, "connect", functools.partial(sqlite3.connect, factory=Connection)),
    ):
        yield counts


@dataclasses.dataclass(frozen=True)
class Verdict:
    ok: bool
    detail: str


Series = Mapping[int, Mapping[str, float]]

_BYTE_SLACK = 4096
_ENVIRONMENT_RATIO = 3.0
_STRICT = ("spawn", "processes", "list_proc")


def _slack(key: str, slack: int) -> float:
    return _BYTE_SLACK if key.endswith("_bytes") else slack


def _judged(row: Mapping[str, float]) -> list[str]:
    others = ("processes", "read_bytes", "write_bytes", "sql", "sql_rows", "sql_search_bytes")
    return [key for key in row if key in COUNT_KEYS or key in others]


def judge_constant(series: Series, *, slack: int = 2, allow: Sequence[str] = ()) -> Verdict:
    sizes = sorted(series)
    smallest, largest = series[sizes[0]], series[sizes[-1]]
    grown = {
        key: (smallest[key], largest[key])
        for key in _judged(smallest)
        if key not in allow and key not in _ENVIRONMENT_KEYS and largest[key] - smallest[key] > _slack(key, slack)
    }
    return Verdict(not grown, f"件数{sizes}の仕事量 {[dict(series[size]) for size in sizes]}、増えた項目 {grown}")


def judge_linear(series: Series, *, ratio: float = 1.5, slack: int = 4) -> Verdict:
    sizes = sorted(series)
    if len(sizes) < 3:
        raise ValueError("線形の判定には3段階の規模が要る")
    small, middle, large = (series[size] for size in sizes[-3:])
    first = sizes[-2] - sizes[-3]
    second = sizes[-1] - sizes[-2]
    worse = {}
    for key in _judged(small):
        if key in _ENVIRONMENT_KEYS:
            continue
        before = max(0.0, middle[key] - small[key]) / first
        after = max(0.0, large[key] - middle[key]) / second
        if after > before * ratio + _slack(key, slack) / second:
            worse[key] = (round(before, 2), round(after, 2))
    return Verdict(not worse, f"件数{sizes}の仕事量 {[dict(series[size]) for size in sizes]}、1件あたりの増分の伸び {worse}")


def judge_against_base(base: Series, candidate: Series, *, ratio: float = 1.25, slack: int = 4) -> Verdict:
    worse = {}
    for size in sorted(set(base) & set(candidate)):
        for key in _judged(candidate[size]):
            if key not in base[size]:
                continue
            before, after = base[size][key], candidate[size][key]
            factor = _ENVIRONMENT_RATIO if key in _ENVIRONMENT_KEYS else ratio
            allowed = before if key in _STRICT else before * factor + _slack(key, slack)
            if after > allowed:
                worse[f"{key}@{size}"] = (before, after)
    return Verdict(not worse, f"基点 {dict(base)}、候補 {dict(candidate)}、悪化した項目 {worse}")


def judge_time(base: Sequence[float], candidate: Sequence[float], *, ratio: float = 1.5, slack: float = 0.0) -> Verdict:
    """候補の最小値が、基点の最小値の`ratio`倍と`slack`の和を超えたときだけ不合格にする。

    マシンの都合による遅れは測った値を大きくする方向にしか働かないため、遅れの最も少ない反復どうしを比べる。
    pyfltr: allow-comment(判断の理由)
    """
    if len(base) < 2 or len(candidate) < 2:
        raise ValueError("時間の判定には、一時的な遅れを除くための2回以上の反復が要る")
    limit = min(base) * ratio + slack
    return Verdict(
        min(candidate) <= limit,
        f"基点 {[round(value, 3) for value in base]}、候補 {[round(value, 3) for value in candidate]}、"
        f"候補の最小値 {min(candidate):.3f}秒、上限 {limit:.3f}秒",
    )


def judge_rate(counts: Mapping[str, float], seconds: float, budgets: Mapping[str, float]) -> Verdict:
    rates = {key: counts[key] / seconds for key in budgets}
    over = {key: round(rate, 2) for key, rate in rates.items() if rate > budgets[key]}
    return Verdict(not over, f"{seconds}秒の仕事量 {dict(counts)}、毎秒 {rates}、予算 {dict(budgets)}、超過 {over}")
