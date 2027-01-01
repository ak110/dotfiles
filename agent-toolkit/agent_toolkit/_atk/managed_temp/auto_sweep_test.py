from __future__ import annotations

import errno
import json
import pathlib
import shutil
import subprocess
import sys
import types

import pytest

from agent_toolkit._atk.managed_temp import auto_sweep, paths, sweep
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._atk.managed_temp.sweep_test_support import _age
from agent_toolkit._testing import isolation

_REMOVE_DISTRIBUTION = """
import runpy, shutil, sys
root = sys.argv[1]
def remove(frame, event, _arg):
    if event == "call" and frame.f_code.co_name == "_collect_diagnostics":
        sys.setprofile(None)
        shutil.rmtree(root)
sys.setprofile(remove)
runpy.run_module("agent_toolkit._atk.managed_temp.auto_sweep", run_name="__main__", alter_sys=True)
"""


_PREPARE_ROOTS = """
from agent_toolkit._atk.managed_temp import paths
print(paths.temp_root(), paths.state_root(), sep="\\n")
"""


def _run(root: pathlib.Path, code: str, *arguments: str) -> str:
    prefix = f"import sys; sys.path[:0] = [{str(root)!r}]\n"
    command = [sys.executable, "-P", "-c", prefix + code, *arguments]
    return subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf-8").stdout


def _failures() -> str:
    return (paths.state_root() / auto_sweep._FAILURES_NAME).read_text(encoding="utf-8")


@pytest.mark.windows
def test_sweep_finishes_after_its_distribution_disappears(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(sweep.MIN_FREE_RATIO_ENV, "0")
    isolation.allow_automatic_sweep(monkeypatch)
    temp_root, state_root = map(pathlib.Path, _run(auto_sweep._ROOT, _PREPARE_ROOTS).splitlines())
    expired = temp_root / "trial-expired"
    record = expired / "trial/state/agent-toolkit/services/agents-server/generation.load.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}", encoding="utf-8")
    _age(expired, days=30)
    root = tmp_path / "distribution"
    source = auto_sweep._ROOT / "agent_toolkit"
    shutil.copytree(source, root / source.name, ignore=shutil.ignore_patterns("__pycache__", "*_test.py", "_testing"))

    _run(root, _REMOVE_DISTRIBUTION, str(root))

    assert not root.exists()
    failures = state_root / auto_sweep._FAILURES_NAME
    assert not failures.exists(), failures.read_text(encoding="utf-8")
    assert not expired.exists()


def test_worker_imports_everything_before_it_starts() -> None:
    code = """
import ast, json, pathlib, sys
from agent_toolkit._atk.managed_temp import auto_sweep
found = []
for name, module in list(sys.modules.items()):
    if name.startswith("agent_toolkit") and (file := getattr(module, "__file__", None)):
        for function in ast.walk(ast.parse(pathlib.Path(file).read_text(encoding="utf-8"))):
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                for node in ast.walk(function):
                    if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("agent_toolkit"):
                        found += [f"{name}.{function.name}" for alias in node.names
                                  if f"{node.module}.{alias.name}" not in sys.modules and node.module not in sys.modules]
print(json.dumps(found))
"""
    eager = "sys.set_lazy_imports_filter(lambda *_: False)\n"
    assert json.loads(_run(auto_sweep._ROOT, eager + code)) == []


def test_an_interrupted_sweep_stays_readable_after_a_reclaim_report(monkeypatch: pytest.MonkeyPatch) -> None:
    pressure = sweep.SpacePressure(100, 5, 20, 15, (("idle", 15),))
    outcomes = iter((ImportError("cannot import name 'service_processes'"), sweep.SweepResult([], (), pressure)))

    def run(**_kwargs: object) -> sweep.SweepResult:
        if isinstance(value := next(outcomes), Exception):
            raise value
        return value

    monkeypatch.setattr(sweep, "sweep_managed_temp", run)
    auto_sweep._run_worker()
    auto_sweep._run_worker()

    failure = _failures()
    assert "途中で止まった: ImportError: cannot import name 'service_processes'" in failure
    assert "所有者" not in failure and str(auto_sweep._ROOT) in failure and "バージョン: 不明" not in failure
    assert failure.startswith("## 20")
    report = (paths.state_root() / auto_sweep._DIAGNOSTICS_NAME).read_text(encoding="utf-8")
    assert "空きが下限" in report and "service_processes" not in report


@pytest.mark.parametrize(
    ("owner", "name", "error"),
    [
        (sweep, "_sweep_locked", OSError(errno.ENOSPC, "No space left on device")),
        (sweep, "_sweep_locked", FileNotFoundError(errno.ENOENT, "No such file", "module.py")),
        (sweep, "sweep_access", OSError(errno.EIO, "I/O error")),
        (paths, "temp_root", ManagedTempError("一時ルートを用意できない", next_action="一時ルートの場所を直す")),
    ],
)
def test_a_sweep_stopped_as_a_whole_is_told_apart_from_a_target(
    monkeypatch: pytest.MonkeyPatch, owner: types.ModuleType, name: str, error: Exception
) -> None:
    sweep._save_sweep_time(paths.state_root(), 0)

    def stop(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(owner, name, stop)
    auto_sweep._run_worker()

    text = _failures()
    assert f"途中で止まった: {type(error).__name__}: {error}" in text and f"in {stop.__name__}" in text
    assert "所有者" not in text and "自動削除できなかった" not in text


def test_undeletable_targets_are_kept_within_a_limit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = auto_sweep._FAILURE_RUNS + 2
    targets = auto_sweep._FAILED_TARGETS + 3
    failures = iter(
        tuple((tmp_path / f"run{run}-{index}", "削除を拒否された") for index in range(targets)) for run in range(runs)
    )
    monkeypatch.setattr(sweep, "sweep_managed_temp", lambda **_kwargs: sweep.SweepResult([], next(failures)))
    for _ in range(runs):
        auto_sweep._run_worker()

    text = _failures()
    assert text.count("## ") == auto_sweep._FAILURE_RUNS and text.index(f"run{runs - 1}-0") < text.index(f"run{runs - 2}-0")
    assert "run1-" not in text and "所有者と権限" in text and "ほかに3件" in text
