"""公開検証コマンドの競合と、実serve・Observerの終了後の引継ぎを観測する。"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator
from dataclasses import dataclass
from typing import TextIO
from unittest import mock

import pytest
import watchdog.observers

from agent_toolkit._atk.lane_test import prepare_lane_verification
from agent_toolkit._common import atomic_file, process_tree
from agent_toolkit._testing import git_repository, late_descendant, verification_acceptance_support

_DRIVER = pathlib.Path(verification_acceptance_support.__file__)
_PLUGIN = _DRIVER.parents[2]


@pytest.mark.asyncio
async def test_ready_is_published_after_complete_json(tmp_path, monkeypatch):
    replace = atomic_file._replace
    observed = []

    def observe(source, destination):
        if destination.name == "serve.ready":
            assert not destination.exists()
            observed.append(json.loads(pathlib.Path(source).read_text(encoding="utf-8")))
            (tmp_path / "serve.release").touch()
        replace(source, destination)

    monkeypatch.setattr(atomic_file, "_replace", observe)
    unrelated = watchdog.observers.Observer()
    unrelated.start()
    try:
        await verification_acceptance_support._serve(tmp_path, failure=False)
        assert unrelated.is_alive()
    finally:
        unrelated.stop()
        unrelated.join()
        assert not unrelated.is_alive()
    assert len(observed) == 1 and observed[0]["port"] > 0
    assert json.loads((tmp_path / "serve.ready").read_text(encoding="utf-8")) == observed[0]


_PROBE = """\
import json, pathlib, sys, time
from pyfltr.command import execution_slot
label, output = sys.argv[1:]
owner = execution_slot.read_owner()
assert owner is not None
for event in ('start', 'end'):
    record = {'label': label, 'event': event, 'time': time.monotonic_ns(), 'owner': owner.pid}
    with pathlib.Path(output).open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(record) + '\\n')
    if event == 'start':
        release = pathlib.Path(output).parent / (label + '.release')
        deadline = time.monotonic() + 30
        while not release.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
print('記録用検証の出力')
print('記録用検証の診断', file=sys.stderr)
"""


def _wait(
    path: pathlib.Path,
    process: subprocess.Popen[str],
    *,
    observed: _ObservedProcess | None = None,
) -> None:
    deadline = time.monotonic() + 30
    while not path.exists():
        returncode = process.poll()
        if returncode is not None:
            if observed is None:
                raise RuntimeError(f"同期点より前に終了した: {process.communicate()}")
            raise RuntimeError(f"同期点より前に終了した: {path}\n{observed.describe(returncode)}")
        if time.monotonic() >= deadline:
            detail = f"\n{observed.describe(process.poll())}" if observed is not None else ""
            raise TimeoutError(f"同期点へ到達しない: {path}{detail}")
        time.sleep(0.01)


def _release_probe(events: pathlib.Path) -> None:
    deadline = time.monotonic() + 30
    while True:
        rows = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()] if events.exists() else []
        for row in rows:
            release = events.parent / (row["label"] + ".release")
            if row["event"] == "start" and not release.exists():
                release.touch()
                return
        assert time.monotonic() < deadline, "実行枠取得後の開始通知が届かない"
        time.sleep(0.01)


@contextlib.contextmanager
def _process(
    argv: list[str],
    environment: dict[str, str],
    cwd: pathlib.Path,
    *,
    stdin: int | None = None,
    stdout: int | TextIO = subprocess.PIPE,
    stderr: int | TextIO = subprocess.PIPE,
) -> Generator[subprocess.Popen[str]]:
    # 停止確認が失敗した場合も、Popen.__exit__の無期限waitで診断を妨げない。
    with process_tree.process_scope(
        argv,
        cwd=cwd,
        env=environment,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as process:
        yield process


@dataclass(frozen=True)
class _ObservedProcess:
    process: subprocess.Popen[str]
    stdout: pathlib.Path
    stderr: pathlib.Path

    def describe(self, returncode: int | None) -> str:
        state = "実行中" if returncode is None else f"終了済み (終了コード {returncode})"
        stdout = _diagnostic_tail(self.stdout)
        stderr = _diagnostic_tail(self.stderr)
        return f"プロセス: PID {self.process.pid} {state}\n標準出力:\n{stdout}\n標準エラー:\n{stderr}"

    def output(self) -> tuple[str, str]:
        return (
            self.stdout.read_text(encoding="utf-8", errors="replace"),
            self.stderr.read_text(encoding="utf-8", errors="replace"),
        )


def _diagnostic_tail(path: pathlib.Path) -> str:
    with path.open("rb") as stream:
        end = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, end - 16_384))
        text = stream.read(16_384).decode("utf-8", errors="replace")
    return "（先頭を省略）\n" + text if end > 16_384 else text


@contextlib.contextmanager
def _observed_process(
    argv: list[str], environment: dict[str, str], cwd: pathlib.Path, root: pathlib.Path, label: str
) -> Generator[_ObservedProcess]:
    stdout = root / f"{label}.out"
    stderr = root / f"{label}.err"
    with (
        stdout.open("w", encoding="utf-8") as out,
        stderr.open("w", encoding="utf-8") as err,
        _process(argv, environment, cwd, stdout=out, stderr=err) as process,
    ):
        yield _ObservedProcess(process, stdout, stderr)


@pytest.mark.parametrize("exited", [False, True])
def test_observed_wait_reports_owned_process_and_streams(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, exited: bool
) -> None:
    ready = tmp_path / "output-ready"
    argv = [
        sys.executable,
        "-c",
        "import pathlib, sys, threading; "
        "print('x' * 131072, flush=True); "
        "print('owned stdout', flush=True); print('owned stderr', file=sys.stderr, flush=True); "
        "pathlib.Path(sys.argv[1]).touch(); "
        "sys.exit(7) if sys.argv[2] == 'True' else threading.Event().wait()",
        str(ready),
        str(exited),
    ]
    with _observed_process(argv, _environment(tmp_path), tmp_path, tmp_path, "owned-probe") as probe:
        missing = tmp_path / "absent.waiting"
        if exited:
            assert probe.process.wait() == 7
            assert ready.is_file()
            error = RuntimeError
        else:
            _wait(ready, probe.process, observed=probe)
            clock = mock.Mock(monotonic=mock.Mock(side_effect=[0.0, 31.0]))
            monkeypatch.setattr(sys.modules[__name__], "time", clock)
            error = TimeoutError
        with pytest.raises(error) as captured:
            _wait(missing, probe.process, observed=probe)
        diagnostic = str(captured.value)
        assert str(missing) in diagnostic and f"PID {probe.process.pid}" in diagnostic
        assert ("終了コード 7" if exited else "実行中") in diagnostic
        assert "標準出力:" in diagnostic and "owned stdout" in diagnostic
        assert "標準エラー:" in diagnostic and "owned stderr" in diagnostic
        assert "先頭を省略" in diagnostic and "x" * 16_385 not in diagnostic


@pytest.mark.parametrize("failing_stream", ["stdout", "stderr"])
@pytest.mark.parametrize("stop_failure", [False, True])
def test_process_closes_both_streams_after_close_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failing_stream: str, stop_failure: bool
) -> None:
    """停止と片方のcloseが失敗しても、両ストリームのcloseを実行する。"""
    process = mock.Mock()
    process.poll.return_value = None
    getattr(process, failing_stream).close.side_effect = OSError("ストリーム回収失敗")
    monkeypatch.setattr(subprocess, "Popen", mock.Mock(return_value=process))
    monkeypatch.setattr(process_tree, "_retained_root", lambda *_args, **_kwargs: [])
    stop = mock.Mock(return_value=None, side_effect=RuntimeError("停止失敗") if stop_failure else None)
    monkeypatch.setattr(process_tree, "stop_owned_process", stop)

    with pytest.raises(OSError, match="ストリーム回収失敗"), _process([], {}, tmp_path):
        pass

    stop.assert_called_once_with(process, context="process_scope", known=[], pins=mock.ANY)
    process.stdout.close.assert_called_once_with()
    process.stderr.close.assert_called_once_with()


def _environment(root: pathlib.Path) -> dict[str, str]:
    return {**os.environ, "PYFLTR_CACHE_DIR": str(root / "pyfltr-cache")}


_FEW_TESTS_PYPROJECT = (
    "[tool.pytest.ini_options]\n"
    "addopts=['-p', 'agent_toolkit._testing.pytest_plugin', '-m', 'not browser and not perf_controls', '-n', '2']\n"
)
# 長い検証の側はworkerを使わない。枠の待ちだけを確かめ、CIの負荷の下ではworkerの起動が時間切れを招く。  pyfltr: allow-comment
_LONG_PYPROJECT = (
    "[tool.pytest.ini_options]\n"
    "addopts=['-p', 'agent_toolkit._testing.pytest_plugin', '-m', 'not browser and not perf_controls']\n"
)
# xdistのworkerで動くと`PYTEST_XDIST_WORKER`が付くため、worker 0で動いたことを試験の成否で確かめる。  pyfltr: allow-comment
_FEW_TESTS_SOURCE = """\
import os, pathlib, time

def test_sample():
    assert "PYTEST_XDIST_WORKER" not in os.environ

def test_failing():
    assert False

def test_blocking():
    release = pathlib.Path(os.environ["SHORT_RELEASE"])
    release.with_suffix(".started").touch()
    deadline = time.monotonic() + 60
    while not release.exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
"""


def _few_tests_project(path: pathlib.Path) -> pathlib.Path:
    path.mkdir()
    (path / "pyproject.toml").write_text(_FEW_TESTS_PYPROJECT, encoding="utf-8")
    (path / "sample_test.py").write_text(_FEW_TESTS_SOURCE, encoding="utf-8")
    for name in ("other_test.py", "third_test.py"):
        (path / name).write_text("def test_other():\n    pass\n", encoding="utf-8")
    return path


def _release(holder: subprocess.Popen[str]) -> None:
    assert holder.stdin is not None
    holder.stdin.close()
    assert holder.wait(timeout=30) == 0


@contextlib.contextmanager
def _holder(
    root: pathlib.Path, label: str, environment: dict[str, str], project: pathlib.Path
) -> Generator[subprocess.Popen[str]]:
    with _process(_driver("hold", root, label), environment, project, stdin=subprocess.PIPE) as holder:
        try:
            yield holder
        finally:
            if holder.poll() is None and (root / f"{label}.ready").exists():
                _release(holder)


@pytest.mark.timeout(240)
def test_few_selected_tests_run_while_long_verifications_hold_both_slots(tmp_path: pathlib.Path) -> None:
    """少数の試験だけを指定した実行は、共有実行枠2つを長い検証が持つ間も、専用の枠で待たずに終わる。  pyfltr: allow-comment"""
    environment = {**_environment(tmp_path), "PYFLTR_EXECUTION_SLOTS": "2", "SHORT_RELEASE": str(tmp_path / "short.release")}
    # 外側のpytestがxdistのworkerで動く時の識別を、子のpytestへ引き継がない。  pyfltr: allow-comment
    for name in [name for name in environment if name == "PYTEST_ADDOPTS" or name.startswith("PYTEST_XDIST_")]:
        del environment[name]
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    project = _few_tests_project(tmp_path / "project")
    long_project = tmp_path / "long-project"
    long_project.mkdir()
    (long_project / "pyproject.toml").write_text(_LONG_PYPROJECT, encoding="utf-8")
    (long_project / "sample_test.py").write_text("def test_sample():\n    pass\n", encoding="utf-8")
    pytest_command = ["-m", "pytest", "-q", "-p", "no:cacheprovider"]
    with contextlib.ExitStack() as stack:
        holders = []
        for label in ("first", "second"):
            holder = stack.enter_context(_holder(tmp_path, label, environment, project))
            holders.append(holder)
            _wait(tmp_path / f"{label}.ready", holder)
        # 長い検証（ディレクトリの指定、引数なし、ブラウザーの選択）は従来どおり共有実行枠を待つ。  pyfltr: allow-comment
        long_runs = {
            label: stack.enter_context(
                _process(_driver("entry", tmp_path, label, *pytest_command, *arguments), environment, long_project)
            )
            for label, arguments in {
                "directory": ["."],
                "no-arguments": [],
                "browser": ["-m", "browser", "sample_test.py"],
            }.items()
        }
        for label, process in long_runs.items():
            _wait(tmp_path / f"{label}.waiting", process)
        # node ID 1件と試験ファイル2つの指定は、保持者の解放の前に試験の結果どおりの終了状態で終わる。  pyfltr: allow-comment
        # `atk run-command`経由でも子のpytestはworkerを使わない（`test_sample`が確かめる）。  pyfltr: allow-comment
        run_command = ["-m", "agent_toolkit._atk.run_command", "--", sys.executable, "-m", "pytest", "-q"]
        for label, argv, code, summary in (
            ("node", [*pytest_command, "sample_test.py::test_sample"], 0, "1 passed"),
            ("files", [*pytest_command, "other_test.py", "third_test.py"], 0, "2 passed"),
            ("failing", [*pytest_command, "sample_test.py::test_failing"], 1, "1 failed"),
            ("run-command", [*run_command, "sample_test.py::test_sample"], 0, None),
            ("run-command-no-plugin", [*run_command, "-p", "no:cacheprovider", "sample_test.py::test_sample"], 0, None),
        ):
            few = stack.enter_context(_process(_driver("entry", tmp_path, label, *argv), environment, project))
            stdout, stderr = few.communicate(timeout=40)
            assert few.returncode == code, f"{label}\n標準出力:\n{stdout}\n標準エラー:\n{stderr}"
            assert (summary is None or summary in stdout) and not (tmp_path / f"{label}.waiting").exists()
        # 上限（1）を超えた少数の試験の実行は、先の少数の試験の実行の終わりだけを待つ。  pyfltr: allow-comment
        blocking = stack.enter_context(
            _process(
                _driver("entry", tmp_path, "blocking", *pytest_command, "sample_test.py::test_blocking"), environment, project
            )
        )
        _wait(tmp_path / "short.started", blocking)
        queued = stack.enter_context(
            _process(_driver("entry", tmp_path, "queued", *pytest_command, "other_test.py"), environment, project)
        )
        _wait(tmp_path / "queued.waiting", queued)
        (tmp_path / "short.release").touch()
        for label, process in (("blocking", blocking), ("queued", queued)):
            stdout, stderr = process.communicate(timeout=40)
            assert process.returncode == 0, f"{label}\n標準出力:\n{stdout}\n標準エラー:\n{stderr}"
            if label == "queued":
                assert stderr.count("その解放を待ってから試験を実行する") == 1, stderr
        assert all(process.poll() is None for process in long_runs.values()), {
            label: process.returncode for label, process in long_runs.items()
        }
        for holder in holders:
            assert holder.poll() is None
            _release(holder)
        for label, process in long_runs.items():
            stdout, stderr = process.communicate(timeout=60)
            expected = 5 if label == "browser" else 0
            assert process.returncode == expected, f"{label}\n標準出力:\n{stdout}\n標準エラー:\n{stderr}"


def test_pytest_collect_only_does_not_wait_for_execution_slot(tmp_path: pathlib.Path) -> None:
    environment = _environment(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    (project / "sample_test.py").write_text("def test_sample():\n    pass\n", encoding="utf-8")
    (project / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\naddopts=['-p', 'agent_toolkit._testing.pytest_plugin']\n", encoding="utf-8"
    )
    argv = ["-m", "pytest", "-p", "no:cacheprovider", "--collect-only", "-q", str(project / "sample_test.py")]
    with contextlib.ExitStack() as stack:
        holder = stack.enter_context(_holder(tmp_path, "holder", environment, project))
        _wait(tmp_path / "holder.ready", holder)
        collecting = stack.enter_context(_process(_driver("entry", tmp_path, "collect", *argv), environment, project))
        stdout, stderr = collecting.communicate(timeout=60)
        assert collecting.returncode == 0, f"標準出力:\n{stdout}\n標準エラー:\n{stderr}"
        assert "sample_test.py::test_sample" in stdout
        assert not (tmp_path / "collect.waiting").exists()
        _release(holder)


def test_two_independent_verifications_run_together_and_third_waits(tmp_path: pathlib.Path) -> None:
    environment = {**_environment(tmp_path), "PYFLTR_EXECUTION_SLOTS": "2"}
    project = tmp_path / "project"
    project.mkdir()
    with contextlib.ExitStack() as stack:
        first = stack.enter_context(_holder(tmp_path, "first", environment, project))
        _wait(tmp_path / "first.ready", first)
        second = stack.enter_context(_holder(tmp_path, "second", environment, project))
        _wait(tmp_path / "second.ready", second)
        third = stack.enter_context(_holder(tmp_path, "third", environment, project))
        # 3件目は2つの枠が埋まっている間は取得できない。待機列への登録を待ってから、未取得を確かめる。
        deadline = time.monotonic() + 30
        while not any((tmp_path / "pyfltr-cache" / "locks").glob("execution.wait-*")):
            assert third.poll() is None and time.monotonic() < deadline
            time.sleep(0.01)
        assert not (tmp_path / "third.ready").exists()
        _release(first)
        _wait(tmp_path / "third.ready", third)
        _release(second)
        _release(third)


@contextlib.contextmanager
def _short_static_environment(
    tmp_path: pathlib.Path,
) -> Generator[
    tuple[
        dict[str, str], dict[str, str], pathlib.Path, list[str], list[str], list[str], list[str], list[str], Callable[[], None]
    ]
]:
    environment = {**_environment(tmp_path), "PYFLTR_EXECUTION_SLOTS": "2", "RUFF_CACHE_DIR": str(tmp_path / "ruff-cache")}
    environment.pop("PYTEST_ADDOPTS", None)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    project = tmp_path / "project"
    project.mkdir()
    (project / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    (project / "unused.py").write_text("import os\n", encoding="utf-8")
    ruff = pathlib.Path(sys.executable).with_name("ruff.exe" if os.name == "nt" else "ruff")
    (project / "pyproject.toml").write_text(
        "[tool.pyfltr]\nruff-check=true\nruff-check-subproject-aware=false\n"
        f"ruff-check-path={json.dumps(str(ruff))}\n"
        f"ruff-format=true\nruff-format-subproject-aware=false\nruff-format-path={json.dumps(str(ruff))}\n"
        "[tool.pyfltr.custom-commands.full-probe]\ntype='linter'\n"
        f"path={json.dumps(sys.executable)}\nargs=['-c','pass']\ntargets=['*.py']\npass-filenames=false\n"
        # `claude-plugin-validate`と同じく、対象のファイルを受け取る独自コマンド。  pyfltr: allow-comment
        "[tool.pyfltr.custom-commands.file-probe]\ntype='linter'\n"
        f"path={json.dumps(sys.executable)}\nargs=['-c','pass']\ntargets=['*.py']\n",
        encoding="utf-8",
    )
    git_repository.init_repository(project, commit_message="検証対象")
    executable = str(pathlib.Path(sys.executable).with_name("pyfltr.exe" if os.name == "nt" else "pyfltr"))
    check = ["run", "--no-fix", "--no-clear", "--output-format=jsonl", "--no-cache", "--no-always-targets"]
    short = [*check, "--commands=ruff-check", "--short-static=ruff-check"]
    verify = [str(_PLUGIN / "agent_toolkit" / "atk.py"), "run-script", "verify-command", "--", "--", executable, *short]
    verification = [*verify[:2], "verification", "--", *short]
    # 対象は隔離したprojectのまま、uv run --frozenには試験を起動したworktreeの環境を使わせる。  pyfltr: allow-comment
    verification_env = {**environment, "UV_PROJECT": str(_PLUGIN.parent), "UV_NO_SYNC": "true"}
    run_command = ["-m", "agent_toolkit._atk.run_command", "--", executable]
    holders: list[subprocess.Popen[str]] = []

    def release_holders() -> None:
        while holders:
            _release(holders.pop())

    with contextlib.ExitStack() as stack:
        for label in ("first", "second"):
            holder = stack.enter_context(_holder(tmp_path, label, environment, project))
            _wait(tmp_path / f"{label}.ready", holder)
            holders.append(holder)
        try:
            yield environment, verification_env, project, check, short, verify, verification, run_command, release_holders
        finally:
            release_holders()


@pytest.mark.timeout(150)
def test_short_static_waiting_checks_wait_until_both_slots_release(tmp_path: pathlib.Path) -> None:
    """ディレクトリ指定と枠外実行不可の検査は、共有枠2つが埋まる間は待ち解放後に終わる。  pyfltr: allow-comment"""
    with (
        _short_static_environment(tmp_path) as (
            environment,
            verification_env,
            project,
            check,
            short,
            _verify,
            verification,
            run_command,
            release_holders,
        ),
        contextlib.ExitStack() as stack,
    ):
        observe_subprocess = verification_acceptance_support.pyfltr_subprocess_wait_observer(tmp_path)
        commands = {
            "verification-directory": ([*verification, "."], observe_subprocess(verification_env, "verification-directory")),
            "directory": (["-m", "pyfltr", *short, "."], environment),
            "full-probe": (
                [
                    "-m",
                    "pyfltr",
                    *check,
                    "--commands=ruff-check,full-probe",
                    "--short-static=ruff-check,full-probe",
                    "sample.py",
                ],
                environment,
            ),
            "run-command-directory": ([*run_command, *short, "."], observe_subprocess(environment, "run-command-directory")),
        }
        waiting = {
            label: stack.enter_context(
                _observed_process(_driver("entry", tmp_path, label, *argv), env, project, tmp_path, label)
            )
            for label, (argv, env) in commands.items()
        }
        for label, probe in waiting.items():
            _wait(tmp_path / f"{label}.waiting", probe.process, observed=probe)
        release_holders()
        for label, probe in waiting.items():
            returncode = probe.process.wait(timeout=60)
            stdout, stderr = probe.output()
            # ディレクトリには指摘のあるファイルが含まれる。  pyfltr: allow-comment
            expected = 0 if label == "full-probe" else 1
            assert returncode == expected, f"{label}\n標準出力:\n{stdout}\n標準エラー:\n{stderr}"
            if label == "run-command-directory":
                assert stderr.count("--short-staticを指定したが") == 1, stderr
            if label == "verification-directory":
                assert any(json.loads(line).get("source") == "execution-slot" for line in stdout.splitlines())


@pytest.mark.timeout(150)
def test_short_static_direct_pyfltr_checks_run_while_slots_are_held(tmp_path: pathlib.Path) -> None:
    """pyfltr直接起動の`--short-static`検査4種は、共有枠2つが埋まる間も待たずに終わる。  pyfltr: allow-comment"""
    with (
        _short_static_environment(tmp_path) as (
            environment,
            _verification_env,
            project,
            check,
            short,
            _verify,
            _verification,
            _run_command,
            _release_holders,
        ),
        contextlib.ExitStack() as stack,
    ):
        for label, argv, code in (
            ("direct", ["-m", "pyfltr", *short, "sample.py"], 0),
            ("direct-failing", ["-m", "pyfltr", *short, "unused.py"], 1),
            ("format", ["-m", "pyfltr", *check, "--commands=ruff-format", "--short-static=ruff-format", "sample.py"], 0),
            ("custom-file", ["-m", "pyfltr", *check, "--commands=file-probe", "--short-static=file-probe", "sample.py"], 0),
        ):
            process = stack.enter_context(_process(_driver("entry", tmp_path, label, *argv), environment, project))
            stdout, stderr = process.communicate(timeout=40)
            assert process.returncode == code, f"{label}\n標準出力:\n{stdout}\n標準エラー:\n{stderr}"
            assert not (tmp_path / f"{label}.waiting").exists()


@pytest.mark.timeout(150)
def test_short_static_atk_checks_run_while_slots_are_held(tmp_path: pathlib.Path) -> None:
    """atk経由の`--short-static`検査3種は、枠が埋まる間も待たずに終わり直接実行と同診断を返す。  pyfltr: allow-comment"""
    with (
        _short_static_environment(tmp_path) as (
            environment,
            verification_env,
            project,
            _check,
            short,
            _verify,
            verification,
            run_command,
            _release_holders,
        ),
        contextlib.ExitStack() as stack,
    ):
        direct_diagnostics = []
        for label, argv, code in (
            ("direct-failing", ["-m", "pyfltr", *short, "unused.py"], 1),
            ("verification", [*verification, "-j", "1", "sample.py"], 0),
            ("verification-failing", [*verification, "--jobs=1", "unused.py"], 1),
            ("run-command-failing", [*run_command, *short, "unused.py"], 1),
        ):
            env = verification_env if label.startswith("verification") else environment
            process = stack.enter_context(_process(_driver("entry", tmp_path, label, *argv), env, project))
            stdout, stderr = process.communicate(timeout=40)
            assert process.returncode == code, f"{label}\n標準出力:\n{stdout}\n標準エラー:\n{stderr}"
            assert not (tmp_path / f"{label}.waiting").exists()
            if label in {"direct-failing", "verification-failing"}:
                rows = [json.loads(line) for line in stdout.splitlines()]
                diagnostics = [row for row in rows if row["kind"] == "diagnostic"]
                if label == "direct-failing":
                    direct_diagnostics = diagnostics
                else:
                    assert diagnostics and diagnostics == direct_diagnostics


@pytest.mark.timeout(150)
def test_short_static_verify_command_runs_and_reuses_while_slots_are_held(tmp_path: pathlib.Path) -> None:
    """`verify-command`経由の検査は、枠が埋まる間も作成・再利用・変更後再実行が待たずに終わる。  pyfltr: allow-comment"""
    with (
        _short_static_environment(tmp_path) as (
            environment,
            _verification_env,
            project,
            _check,
            _short,
            verify,
            _verification,
            _run_command,
            _release_holders,
        ),
        contextlib.ExitStack() as stack,
    ):
        focused = stack.enter_context(
            _process(_driver("entry", tmp_path, "verify", *verify, "sample.py"), environment, project)
        )
        stdout, stderr = focused.communicate(timeout=40)
        assert focused.returncode == 0, f"{stdout}\n{stderr}"
        assert not (tmp_path / "verify.waiting").exists()
        record_path = pathlib.Path(json.loads(stdout)["record_path"])
        record = json.loads(record_path.read_text(encoding="utf-8"))
        assert record["child_exit_code"] == 0 and record["pyfltr_run"]["schema"] == "pyfltr-run-v1"
        reuse = [*verify[:4], "--reuse", str(record_path), *verify[4:], "sample.py"]
        for dirty in (False, True):
            if dirty:
                (project / "sample.py").write_text("VALUE = 2\n", encoding="utf-8")
            repeated = stack.enter_context(_process(_driver("entry", tmp_path, "repeat", *reuse), environment, project))
            out, err = repeated.communicate(timeout=40)
            assert repeated.returncode == 0, f"{out}\n{err}"
            if dirty:
                assert "reused_from" not in json.loads(out)
            else:
                assert json.loads(out)["reused_from"] == str(record_path)


def _driver(mode: str, root: pathlib.Path, label: str, *argv: str) -> list[str]:
    return [sys.executable, str(_DRIVER), mode, str(root), label, *argv]


@pytest.mark.parametrize("failure", ["exit-before-ready", "body"])
def test_process_reclaims_real_child_and_pipes_on_failure(tmp_path: pathlib.Path, failure: str) -> None:
    """ready待機中の終了とwith本体の例外でも、元の診断と実子・両パイプの回収を保持する。"""
    script = tmp_path / "child.py"
    script.write_text(
        "import pathlib, sys, time\n"
        "print('child-stdout', flush=True)\n"
        "print('child-stderr', file=sys.stderr, flush=True)\n"
        "if sys.argv[1] == 'exit-before-ready':\n"
        "    sys.exit(7)\n"
        "pathlib.Path(sys.argv[2]).touch()\n" + late_descendant.held_source(tmp_path / "failure.release"),
        encoding="utf-8",
    )
    ready = tmp_path / "child.ready"
    expected = "同期点より前に終了した.*child-stdout.*child-stderr" if failure == "exit-before-ready" else "本体の例外"
    process = None
    with (
        pytest.raises(RuntimeError, match=expected),
        _process([sys.executable, str(script), failure, str(ready)], _environment(tmp_path), tmp_path) as child,
    ):
        process = child
        _wait(ready, process)
        raise RuntimeError("本体の例外")
    assert process is not None
    assert process.poll() is not None
    assert process.returncode == 7 if failure == "exit-before-ready" else process.returncode != 0
    assert process.stdout is not None and process.stdout.closed
    assert process.stderr is not None and process.stderr.closed


@pytest.mark.timeout(60)
def test_public_verification_entries_share_one_execution_interval(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    record_property: Callable[[str, object], None],
) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(_PROBE, encoding="utf-8")
    events = tmp_path / "events.jsonl"
    lane = prepare_lane_verification(
        tmp_path / "lane-case", monkeypatch, capsys, [sys.executable, str(probe), "lane", str(events)]
    )
    environment = _environment(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    (project / "work.py").write_text("# 検証対象\n", encoding="utf-8")
    (project / "probe_test.py").write_text(
        "import subprocess\n"
        "def test_record():\n"
        f"    subprocess.run({[sys.executable, str(probe), 'pytest', str(events)]!r}, check=True)\n",
        encoding="utf-8",
    )
    (project / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\naddopts=['-p', 'agent_toolkit._testing.pytest_plugin']\n"
        "[tool.pyfltr.custom-commands.probe]\ntype='linter'\n"
        f"path={json.dumps(sys.executable)}\nargs={json.dumps([str(probe), 'pyfltr', str(events)])}\n"
        "targets=['*.py']\npass-filenames=false\n",
        encoding="utf-8",
    )
    commands = {
        "lane": lane[1:],
        # 試験ファイルの指定は専用の枠へ移るため、共有実行枠を使うディレクトリの指定で観測する。  pyfltr: allow-comment
        "pytest": ["-m", "pytest", "-p", "no:cacheprovider", "-q", str(project)],
        "pyfltr": ["-m", "pyfltr", "run", "--commands=probe", "--no-cache", "--no-fix", "--no-clear", str(project / "work.py")],
    }
    observed = {}
    with contextlib.ExitStack() as stack:
        holder = stack.enter_context(_holder(tmp_path, "holder", environment, project))
        _wait(tmp_path / "holder.ready", holder)
        running = {
            label: stack.enter_context(_process(_driver("entry", tmp_path, label, *entry), environment, project))
            for label, entry in commands.items()
        }
        for label in commands:
            _wait(tmp_path / f"{label}.waiting", running[label])
        assert not events.exists()
        _release(holder)
        for _ in commands:
            _release_probe(events)
        for label, process in running.items():
            stdout, stderr = process.communicate(timeout=40)
            # タプルのreprでは子pytestのtraceback中央が省略されるため、診断は文字列で渡す。
            assert process.returncode == 0, f"{label}\n標準出力:\n{stdout}\n標準エラー:\n{stderr}"
            observed[label] = {"stdout": stdout, "stderr": stderr}
    intervals = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    assert len(intervals) == 6
    assert {row["label"] for row in intervals} == set(commands)
    assert len({row["owner"] for row in intervals}) == 3
    for start, end in zip(intervals[::2], intervals[1::2], strict=True):
        assert start["event"] == "start" and end["event"] == "end"
        assert start["label"] == end["label"] and start["time"] < end["time"]
    assert all(end["time"] <= start["time"] for end, start in zip(intervals[1::2], intervals[2::2], strict=False))
    record_property(
        "shared_execution_observation", json.dumps({"intervals": intervals, "outputs": observed}, ensure_ascii=False)
    )


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.real_observer
@pytest.mark.timeout(25)
def test_real_serve_releases_observer_before_next_verification(
    tmp_path: pathlib.Path, failure: bool, record_property: Callable[[str, object], None]
) -> None:
    """実HTTP配信の観測・失敗後にObserverを終了し、次の独立検証が進む。"""
    environment = _environment(tmp_path)
    probe = tmp_path / "probe.py"
    probe.write_text(_PROBE, encoding="utf-8")
    events = tmp_path / "next.jsonl"
    with contextlib.ExitStack() as stack:
        server = stack.enter_context(
            _process(_driver("serve", tmp_path, "failure" if failure else "success"), environment, tmp_path)
        )
        _wait(tmp_path / "serve.ready", server)
        port = json.loads((tmp_path / "serve.ready").read_text(encoding="utf-8"))["port"]
        deadline = time.monotonic() + 20
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while True:
            try:
                with opener.open(f"http://127.0.0.1:{port}/", timeout=2) as response:
                    assert response.status == 200
                break
            except urllib.error.URLError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        project = tmp_path / "next-project"
        project.mkdir()
        (project / "probe_test.py").write_text(
            "import subprocess\n"
            "def test_record():\n"
            f"    subprocess.run({[sys.executable, str(probe), 'next', str(events)]!r}, check=True)\n",
            encoding="utf-8",
        )
        (project / "pyproject.toml").write_text(
            "[tool.pytest.ini_options]\naddopts=['-p', 'agent_toolkit._testing.pytest_plugin']\n", encoding="utf-8"
        )
        following = stack.enter_context(
            _process(
                _driver("entry", tmp_path, "next", "-m", "pytest", "-p", "no:cacheprovider", "-q", str(project)),
                environment,
                project,
            )
        )
        _wait(tmp_path / "next.waiting", following)
        assert not events.exists()
        (tmp_path / "serve.release").touch()
        stdout, stderr = server.communicate(timeout=20)
        assert server.returncode == (1 if failure else 0), (stdout, stderr)
        _release_probe(events)
        next_stdout, next_stderr = following.communicate(timeout=20)
        assert following.returncode == 0, (next_stdout, next_stderr)
    stopped = json.loads((tmp_path / "serve.stopped").read_text(encoding="utf-8"))
    assert stopped and not any(thread["alive"] for thread in stopped)
    assert [json.loads(line)["event"] for line in events.read_text(encoding="utf-8").splitlines()] == ["start", "end"]
    record_property(
        "serve_shutdown_observation",
        json.dumps(
            {
                "watcher_threads": stopped,
                "serve_stdout": stdout,
                "serve_stderr": stderr,
                "next_stdout": next_stdout,
                "next_stderr": next_stderr,
            },
            ensure_ascii=False,
        ),
    )
