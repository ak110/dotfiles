import contextlib
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import textwrap
import time
import xml.etree.ElementTree as ET
from collections.abc import Generator
from typing import cast

import psutil
import pytest
from pyfltr.command import execution_slot

from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import sweep
from agent_toolkit._common import storage_locations
from agent_toolkit._testing import file_shards, helpers, late_descendant, pytest_plugin, xdist_stop
from agent_toolkit._testing.git_repository import init_repository, run_git
from agent_toolkit._testing.pytest_plugin_support import _run_child_pytest


def test_dedicated_basetemp_survives_pytest_but_cannot_be_used_twice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_variable = "LOCALAPPDATA" if os.name == "nt" else "XDG_CACHE_HOME"
    monkeypatch.setenv(cache_variable, str(tmp_path / "private-cache"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "dedicated-pytest")
    basetemp = managed_temp.create_output_temp("pytest-verification") / "fixtures"
    other = managed_temp.create_managed_temp("pytest-fixtures")
    (other / sweep.OWNER_FILE).write_text("2147483647", encoding="ascii")
    protected_file = other / "untouched"
    protected_file.write_text("別の実行", encoding="utf-8")
    (tmp_path / "probe_test.py").write_text(
        f"def test_probe(tmp_path):\n    assert str(tmp_path.parent) == {str(basetemp)!r}\n    (tmp_path / 'ran').touch()\n",
        encoding="utf-8",
    )
    result = _run_child_pytest(tmp_path, f"--basetemp={basetemp}", "probe_test.py")
    assert result.returncode == 0, result.stdout + result.stderr
    (made,) = {path.resolve() for path in basetemp.glob("*/ran")}
    mark = basetemp.parent / sweep.OWNER_FILE
    assert not sweep.owner_alive(mark.read_text(encoding="ascii"))

    refused = _run_child_pytest(tmp_path, "--basetemp", str(basetemp), "probe_test.py")
    assert refused.returncode == pytest.ExitCode.USAGE_ERROR, refused.stdout + refused.stderr
    assert "空の専用領域" in refused.stderr
    assert made.exists()
    assert protected_file.read_text(encoding="utf-8") == "別の実行"


def test_dedicated_basetemp_does_not_initialize_an_overriding_path(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_variable = "LOCALAPPDATA" if os.name == "nt" else "XDG_CACHE_HOME"
    monkeypatch.setenv(cache_variable, str(tmp_path / "private-cache"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "dedicated-pytest")
    basetemp = managed_temp.create_output_temp("pytest-verification") / "fixtures"
    shared = tmp_path / "shared"
    shared.mkdir()
    protected_file = shared / "keep"
    protected_file.touch()
    (tmp_path / "probe_test.py").write_text("def test_probe(tmp_path):\n    pass\n", encoding="utf-8")
    result = _run_child_pytest(tmp_path, f"--basetemp={basetemp}", "--basetemp", str(shared), "probe_test.py")
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "起動引数に1回だけ" in result.stderr
    assert protected_file.exists()
    assert not basetemp.exists()
    assert not (basetemp.parent / sweep.OWNER_FILE).exists()


def test_release_keeps_interpreter_resource_tracker(tmp_path: pathlib.Path) -> None:
    evidence = tmp_path / "evidence.json"
    (tmp_path / "tracker_test.py").write_text(
        textwrap.dedent(f"""\
            import json, multiprocessing, pathlib, subprocess, sys
            from multiprocessing import resource_tracker

            KEPT = []

            def test_probe():
                KEPT.append(multiprocessing.get_context("spawn").Semaphore())
                child = subprocess.Popen([sys.executable, "-c", {late_descendant.held_source(tmp_path / "tracker.release")!r}])
                pathlib.Path({str(evidence)!r}).write_text(json.dumps({{
                    "tracker": resource_tracker._resource_tracker._pid, "child": child.pid,
                }}), encoding="utf-8")
        """),
        encoding="utf-8",
    )
    result = _run_child_pytest(tmp_path, "tracker_test.py")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "relaunching" not in result.stderr, result.stderr
    observed = json.loads(evidence.read_text(encoding="utf-8"))
    assert observed["tracker"] is not None

    with contextlib.suppress(psutil.NoSuchProcess):
        assert psutil.Process(observed["child"]).status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)


@pytest.mark.parametrize("workers", [0, 2])
def test_collection_binds_import_time_home_to_basetemp(tmp_path: pathlib.Path, workers: int) -> None:
    (tmp_path / "home_probe.py").write_text("import pathlib\n\nHOME = pathlib.Path.home()\n", encoding="utf-8")
    (tmp_path / "home_test.py").write_text(
        textwrap.dedent(f"""\
            import os, pathlib
            import home_probe

            def test_probe(pytestconfig, tmp_path):
                assert home_probe.HOME == pathlib.Path(pytestconfig.option.basetemp) / "import-time-home"
                assert home_probe.HOME != pathlib.Path({str(pathlib.Path.home())!r})
                assert pathlib.Path.home() == tmp_path / "home"
        """),
        encoding="utf-8",
    )
    arguments = ["-p", "xdist.plugin", "-n", str(workers)] if workers else []
    result = _run_child_pytest(tmp_path, *arguments, "home_test.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_test_outside_the_repository_is_isolated_by_the_configuration_alone(tmp_path: pathlib.Path) -> None:
    root = pathlib.Path(pytest_plugin.__file__).resolve().parents[3]
    if not (root / "pyproject.toml").is_file():
        pytest.skip("配布先ではリポジトリの設定がない")
    outside = tmp_path / "outside_test.py"
    outside.write_text(
        textwrap.dedent("""\
            import sys
            from agent_toolkit._common import agents_db_storage

            def test_probe(tmp_path):
                assert "playwright" not in sys.modules and "quart" not in sys.modules
                with agents_db_storage.connect():
                    pass
                database = agents_db_storage.database_path()
                assert database.is_file() and database.is_relative_to(tmp_path)
        """),
        encoding="utf-8",
    )
    environment = {name: value for name, value in os.environ.items() if name != storage_locations.TEST_ISOLATION_ENV}
    command = [sys.executable, "-m", "pytest", "-n", "0", "-p", "no:cacheprovider", "-c", "pyproject.toml", "--rootdir", "."]
    result = subprocess.run(
        [*command, str(outside)],
        cwd=root,
        env=environment | {"PYFLTR_CACHE_DIR": str(tmp_path / "pyfltr")},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="時刻帯の固定はtime.tzsetがある環境だけを対象にする")
def test_time_zone_is_utc_regardless_of_host(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    (tmp_path / "zone_test.py").write_text(
        textwrap.dedent("""\
            import subprocess, sys, time

            OFFSET_AT_COLLECTION = time.localtime().tm_gmtoff

            def test_probe():
                child = [sys.executable, "-c", "import time; print(time.localtime().tm_gmtoff)"]
                output = subprocess.run(child, capture_output=True, text=True, check=True).stdout
                assert (OFFSET_AT_COLLECTION, time.localtime().tm_gmtoff, int(output)) == (0, 0, 0)
        """),
        encoding="utf-8",
    )
    result = _run_child_pytest(tmp_path, "zone_test.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_agents_server_logging_reclaimed_before_next_test(tmp_path: pathlib.Path) -> None:
    package = tmp_path / "sample"
    package.mkdir()
    (package / "__init__.py").touch()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent("""\
            import pathlib
            from agent_toolkit._testing import pytest_plugin, shared_fixtures

            def pytest_configure(config):
                shared_fixtures._PACKAGE_ROOT = pathlib.Path(__file__).parent / "sample"
        """),
        encoding="utf-8",
    )
    (package / "logging_test.py").write_text(
        textwrap.dedent("""\
            import logging
            from agent_toolkit._agents_server import logging_config
            from agent_toolkit._common import state_paths

            SERVER = logging.getLogger("agent-toolkit.agents-server")
            BEFORE = (tuple(SERVER.handlers), SERVER.level, SERVER.propagate)

            def test_a_configures_logging(capsys, monkeypatch, tmp_path):
                logging_config.configure_logging()
                assert SERVER.handlers

            def test_b_later_warning_reaches_capture(capsys, caplog):
                assert (tuple(SERVER.handlers), SERVER.level, SERVER.propagate) == BEFORE
                logging.getLogger("agent-toolkit.agents-server.probe").warning("後続の警告")
                assert "Logging error" not in capsys.readouterr().err
                assert "後続の警告" in caplog.text
        """),
        encoding="utf-8",
    )
    result = _run_child_pytest(tmp_path, "-v", "sample/logging_test.py")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout


def test_pytest_notifies_once_while_waiting_for_slot_held_by_other_process(tmp_path: pathlib.Path) -> None:
    probe = tmp_path / "probe_test.py"
    probe.write_text("def test_probe():\n    pass\n", encoding="utf-8")
    holder_script = tmp_path / "holder.py"
    holder_script.write_text(
        textwrap.dedent("""\
            import pathlib, sys, time
            from pyfltr.command import execution_slot

            with execution_slot.hold(label="holder-probe"):
                print("held", flush=True)
                release = pathlib.Path(sys.argv[1])
                deadline = time.monotonic() + 60
                while not release.exists() and time.monotonic() < deadline:
                    time.sleep(0.1)
        """),
        encoding="utf-8",
    )
    release = tmp_path / "release"
    error_path = tmp_path / "child.stderr"
    environment = {**os.environ, "PYFLTR_CACHE_DIR": str(tmp_path / "pyfltr"), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    environment.pop("PYTEST_ADDOPTS", None)
    child_argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts="]
    child_argv += ["-p", pytest_plugin.__name__, str(probe)]
    with (
        subprocess.Popen(
            [sys.executable, str(holder_script), str(release)],
            env=environment,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ) as holder,
        error_path.open("w", encoding="utf-8") as error_stream,
    ):
        try:
            assert holder.stdout is not None
            assert holder.stdout.readline().strip() == "held"
            with subprocess.Popen(
                child_argv,
                cwd=tmp_path,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=error_stream,
                text=True,
                encoding="utf-8",
            ) as child:
                deadline = time.monotonic() + 60
                while "実行枠を保持している" not in error_path.read_text(encoding="utf-8"):
                    assert child.poll() is None, error_path.read_text(encoding="utf-8")
                    assert time.monotonic() < deadline
                    time.sleep(0.1)
                release.touch()
                output, _ = child.communicate(timeout=60)
        finally:
            release.touch()
            holder.wait(timeout=60)
    errors = error_path.read_text(encoding="utf-8")
    assert child.returncode == 0, (output, errors)
    assert errors.count("実行枠を保持している") == 1
    assert f"label=holder-probe、pid={holder.pid}" in errors
    assert "待機時間は試験の処理時間に含まれない" in errors


@pytest.mark.parametrize("mode", ["weighted", "unknown", "missing", "invalid"])
def test_test_shards_partition_files_across_runs(tmp_path: pathlib.Path, mode: str) -> None:
    files = ["a_test.py", "b_test.py", "pkg/c_test.py", "pkg/d_test.py"]
    (tmp_path / "pkg").mkdir()
    for index, name in enumerate(files):
        (tmp_path / name).write_text(
            f"import pathlib\npathlib.Path(__file__).with_suffix('.loaded').touch()\ndef test_{index}(): pass\n"
            f"def test_more_{index}(): pass\n",
            encoding="utf-8",
        )
    (tmp_path / "recorded.py").write_text(
        "import pathlib\nfrom agent_toolkit._testing import pytest_plugin\n"
        "pytest_plugin.__file__ = str(pathlib.Path(__file__).with_name('pytest_plugin.py'))\n",
        encoding="utf-8",
    )
    records = {
        "weighted": {"a_test.py": 8, "b_test.py": 4, "pkg/c_test.py": 4, "pkg/d_test.py": 2},
        "unknown": {"a_test.py": 6, "b_test.py": 2},
        "invalid": {"a_test.py": -1},
    }
    if mode != "missing":
        (tmp_path / "test_durations.json").write_text(json.dumps({"linux_files": records[mode]}), encoding="utf-8")
    load_record = ("-p", "recorded")
    if mode == "invalid":
        result = _run_child_pytest(tmp_path, *load_record, "--test-shard=1/2")
        assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
        assert "所要が不正" in result.stderr
        return
    expected = {
        "weighted": [{0, 3}, {1, 2}],
        "unknown": [{0}, {1, 2, 3}],
        "missing": [{0, 2}, {1, 3}],
    }[mode]
    for index, targets in ((1, ["."]), (2, ["pkg/d_test.py", "pkg/c_test.py", "b_test.py", "a_test.py"])):
        workers = ["-p", "xdist.plugin", "-n", "2"] if mode == "weighted" else []
        result = _run_child_pytest(tmp_path, "-rA", *load_record, *workers, f"--test-shard={index}/2", *targets)
        assert result.returncode == 0, result.stdout + result.stderr
        executed = sorted(re.findall(r"^PASSED (\S+)$", result.stdout, re.MULTILINE))
        own = sorted(expected[index - 1])
        assert executed == sorted(f"{files[i]}::{name}" for i in own for name in (f"test_{i}", f"test_more_{i}"))
        loaded = {i for i, name in enumerate(files) if (tmp_path / name).with_suffix(".loaded").exists()}
        assert loaded == set(own)
        for path in tmp_path.rglob("*.loaded"):
            path.unlink()


def test_recorded_long_tests_start_first_on_separate_workers(tmp_path: pathlib.Path) -> None:
    (tmp_path / "probe_test.py").write_text(
        "import os, pathlib, pytest\n@pytest.mark.parametrize('index', range(12))\ndef test_probe(index):\n"
        "    with pathlib.Path(__file__).with_name(os.environ['PYTEST_XDIST_WORKER'] + '.ran').open('a') as stream:\n"
        "        stream.write(f'{index}\\n')\n",
        encoding="utf-8",
    )
    durations = {
        "probe_test.py::test_probe[4]": 70.0,
        "probe_test.py::test_probe[5]": 30.0,
        "probe_test.py::test_probe[3]": 1.0,
    }
    (tmp_path / "long.json").write_text(
        json.dumps(
            {
                "short": {key: value for key, value in durations.items() if value != 30},
                "linux_extra": {"probe_test.py::test_probe[5]": 30.0},
                "windows": durations,
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "recorded.py").write_text(
        "import pathlib\nfrom agent_toolkit._testing import worker_order\n"
        "worker_order._RECORD = pathlib.Path(__file__).with_name('long.json')\n",
        encoding="utf-8",
    )
    result = _run_child_pytest(tmp_path, "-p", "recorded", "-p", "xdist.plugin", "-n", "2", "--dist=worksteal")
    assert result.returncode == 0, result.stdout + result.stderr
    ran = [[int(line) for line in path.read_text().split()] for path in tmp_path.glob("*.ran")]
    assert sorted(indexes[0] for indexes in ran) == [4, 5]
    assert sorted(index for indexes in ran for index in indexes) == list(range(12))


def test_shard_weights_ignore_files_the_marker_deselects() -> None:
    seconds = {"browser_test.py": 100.0, "a_test.py": 4.0, "b_test.py": 3.0}
    assigned = file_shards.assign(seconds, seconds, 2, frozenset({"browser_test.py"}))
    assert assigned["a_test.py"] != assigned["b_test.py"]


def test_invalid_test_shard_stops_before_collection(tmp_path: pathlib.Path) -> None:
    (tmp_path / "probe_test.py").write_text("def test_probe():\n    pass\n", encoding="utf-8")
    result = _run_child_pytest(tmp_path, "--test-shard=4/3", "probe_test.py")
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "--test-shard=INDEX/COUNT" in result.stderr
    assert "passed" not in result.stdout


@pytest.mark.parametrize(
    "targets",
    [
        ["missing_test.py"],
        ["valid_test.py", "missing_test.py"],
    ],
    ids=["file", "mixed"],
)
def test_parallel_collection_preserves_usage_error(tmp_path: pathlib.Path, targets: list[str]) -> None:
    (tmp_path / "valid_test.py").write_text("def test_valid():\n    pass\n", encoding="utf-8")
    serial = _run_child_pytest(tmp_path, *targets, plugin=xdist_stop.__name__)
    assert serial.returncode == pytest.ExitCode.USAGE_ERROR, serial.stdout + serial.stderr
    expected = [line for line in serial.stderr.splitlines() if line.startswith("ERROR:")]
    assert expected, serial.stderr
    plugin = pytest_plugin.__name__ if len(targets) > 1 else xdist_stop.__name__
    parallel = _run_child_pytest(tmp_path, "-p", "xdist.plugin", "-n", "2", *targets, plugin=plugin)
    assert parallel.returncode == serial.returncode, parallel.stdout + parallel.stderr
    assert all(message in parallel.stderr for message in expected), (expected, parallel.stderr)
    assert "引数のパス・node IDを確認して修正し、pytestを再実行してください。" in parallel.stderr


@pytest.mark.parametrize(
    ("markexpr", "name", "body", "expected"),
    [
        ("windows", "posix_only_test.py", "import os\n_UID = os.getuid()\n", True),
        ("windows", "boundary_test.py", "import pytest\n\npytestmark = pytest.mark.windows\n", False),
        ("windows", "helper.py", "import os\n", None),
        ("not browser and not perf_controls", "posix_only_test.py", "import os\n_UID = os.getuid()\n", None),
    ],
    ids=["unmarked", "marked", "not-test-module", "other-expression"],
)
def test_windows_selection_skips_unmarked_test_modules(
    tmp_path: pathlib.Path, markexpr: str, name: str, body: str, expected: bool | None
) -> None:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")

    class Config:
        stash = pytest.Stash()

        def getoption(self, option: str) -> str:
            assert option == "markexpr"
            return markexpr

    assert pytest_plugin.pytest_ignore_collect(path, cast(pytest.Config, Config())) is expected


_SLOT_PROBE = """\
import json, os, pathlib, time
import pytest

@pytest.mark.parametrize("index", range(int(os.environ["SLOT_CASES"])))
def test_slow(index):
    evidence = pathlib.Path(os.environ["SLOT_EVIDENCE"])
    queued = pathlib.Path(os.environ["SLOT_QUEUED"])
    # 最初の試験の完了後に始まる試験は、待機者が実行枠の待ち列へ並んだ印を見てから進む。
    # 待機者の起動の速さに左右されず、残りの試験の実行中に待機者が並んでいる状態を作る。
    deadline = time.monotonic() + 60
    while list(evidence.glob("test-*.json")) and not queued.exists():
        assert time.monotonic() < deadline, "待機者が待ち列へ並ばない"
        time.sleep(0.02)
    result = {"pid": os.getpid(), "queued": queued.exists(), "ended": time.monotonic_ns()}
    (evidence / f"test-{index}.json").write_text(json.dumps(result), encoding="utf-8")
    assert os.environ.get("SLOT_FAIL") != str(index)
    if os.environ.get("SLOT_INTERRUPT") == str(index):
        raise KeyboardInterrupt
"""


_SLOT_WAITER = """\
import json, os, pathlib, sys, time
from pyfltr.command import execution_slot

# `on_wait`は待ち列への登録後に呼ばれるため、印は登録の完了を示す。
queued = pathlib.Path(os.environ["SLOT_QUEUED"])

def mark(_owner=None):
    queued.write_text("", encoding="utf-8")

with execution_slot.hold(label="waiter-probe", on_wait=mark):
    waited = queued.exists()
    started = time.monotonic_ns()
    if not waited:
        mark()
    output = pathlib.Path(sys.argv[1])
    temporary = output.with_suffix(".tmp")
    temporary.write_text(json.dumps({"started": started, "waited": waited}), encoding="utf-8")
    temporary.replace(output)
"""


_SLOT_OUTER = """\
import subprocess, sys
from pyfltr.command import execution_slot

with execution_slot.hold(label="outer-probe"):
    raise SystemExit(subprocess.run(sys.argv[1:], check=False).returncode)
"""


_SLOT_RUN_COMMAND = """\
import json, os, pathlib, sys
from agent_toolkit._atk import run_command

record, code, failure = run_command.execute(sys.argv[1:], pathlib.Path.cwd(), 90, verification=True)
pathlib.Path(os.environ["SLOT_RECORD"]).write_text(json.dumps(record), encoding="utf-8")
sys.stdout.write(pathlib.Path(record["stdout_path"]).read_text(encoding="utf-8"))
sys.stderr.write(pathlib.Path(record["stderr_path"]).read_text(encoding="utf-8"))
raise SystemExit(code)
"""


@pytest.mark.parametrize(
    ("workers", "route", "mode"),
    [
        (2, "direct", "pass"),
        (0, "direct", "pass"),
        (2, "direct", "fail"),
        (0, "direct", "interrupt"),
        (0, "inherited", "pass"),
        (0, "pyfltr", "pass"),
        (2, "run-command", "pass"),
        pytest.param(2, "idle-fork", "pass", marks=pytest.mark.skipif(not hasattr(os, "fork"), reason="フォーク未対応")),
    ],
)
@pytest.mark.timeout(120)
def test_pytest_holds_slot_until_all_tests_finish(tmp_path: pathlib.Path, workers: int, route: str, mode: str) -> None:
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    probe = _SLOT_PROBE
    if route == "idle-fork":
        (tmp_path / "fork.py").write_text("pass\n", encoding="utf-8")
        probe = probe.replace(
            "    evidence =",
            "    from agent_toolkit._testing import fork_runner\n"
            "    assert fork_runner.run_script(pathlib.Path(__file__).with_name('fork.py')).returncode == 0\n"
            "    evidence =",
            1,
        )
    (tmp_path / "probe_test.py").write_text(probe, encoding="utf-8")
    (tmp_path / "waiter.py").write_text(_SLOT_WAITER, encoding="utf-8")
    (tmp_path / "outer.py").write_text(_SLOT_OUTER, encoding="utf-8")
    (tmp_path / "run_command.py").write_text(_SLOT_RUN_COMMAND, encoding="utf-8")
    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    cases = max(workers, 1) + 1
    environment.update(
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYFLTR_CACHE_DIR=str(tmp_path / "pyfltr"),
        SLOT_CASES=str(cases),
        SLOT_EVIDENCE=str(evidence),
        SLOT_QUEUED=str(tmp_path / "queued"),
        SLOT_RECORD=str(tmp_path / "run-command.json"),
    )
    if mode == "fail":
        environment["SLOT_FAIL"] = str(cases - 1)
    elif mode == "interrupt":
        environment["SLOT_INTERRUPT"] = str(cases - 1)
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=", "-p", pytest_plugin.__name__]
    argv += [
        "-p",
        "xdist.plugin",
        "-n",
        str(workers),
        "--junitxml",
        str(tmp_path / "pytest.xml"),
        str(tmp_path / "probe_test.py"),
    ]
    if route == "inherited":
        argv = [sys.executable, str(tmp_path / "outer.py"), *argv]
    elif route in ("pyfltr", "run-command"):
        pytest_bin = pathlib.Path(sys.executable).with_name("pytest.exe" if os.name == "nt" else "pytest")
        assert pytest_bin.is_file()
        (tmp_path / "pyproject.toml").write_text(
            '[tool.pyfltr]\npytest = true\npytest-runner = "direct"\nrespect-gitignore = false\n'
            f"pytest-path = {json.dumps(str(pytest_bin))}\npytest-args = {json.dumps(argv[3:-1])}\n",
            encoding="utf-8",
        )
        argv = [sys.executable, "-m", "pyfltr", "run", "--verbose", "--commands=pytest", "probe_test.py"]
        if route == "run-command":
            argv = [sys.executable, str(tmp_path / "run_command.py"), *argv]
    waited = tmp_path / "waiter.json"
    with subprocess.Popen(
        argv, cwd=tmp_path, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8"
    ) as child:
        deadline = time.monotonic() + 60
        while not list(evidence.glob("test-*.json")):
            assert child.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        with subprocess.Popen([sys.executable, str(tmp_path / "waiter.py"), str(waited)], env=environment) as waiter:
            try:
                output, _ = child.communicate(timeout=90)
                waiter.wait(timeout=60)
            finally:
                if waiter.poll() is None:
                    waiter.kill()
                    waiter.wait()
    assert waiter.returncode == 0
    assert child.returncode == {"pass": 0, "fail": 1, "interrupt": 2}[mode], output
    if mode != "interrupt":
        assert len(ET.parse(tmp_path / "pytest.xml").findall(".//testcase")) == cases
    tests = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(evidence.glob("test-*.json"))]
    assert len(tests) == cases
    assert len({test["pid"] for test in tests}) == max(workers, 1), tests
    assert any(test["queued"] for test in tests), tests
    window = json.loads(waited.read_text(encoding="utf-8"))
    assert window["waited"], window
    assert max(test["ended"] for test in tests) <= window["started"], (window, tests)
    if route == "run-command":
        record = json.loads((tmp_path / "run-command.json").read_text(encoding="utf-8"))
        assert record["child_exit_code"] == record["wrapper_exit_code"] == 0
        assert not record["timed_out"] and record["failure"] is None
        assert all(wait["kind"] == "initial" for wait in record["timing"]["slot_waits"])


def test_reclaim_stale_pytest_fixtures_keeps_running_owner(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "temp-root"
    root.mkdir()
    monkeypatch.setattr(managed_temp, "temp_root_path", lambda: root)
    with subprocess.Popen([sys.executable, "-c", "pass"]) as finished:
        finished.wait()
        dead_token = f"{finished.pid} "
    live = root / "pytest-fixtures-live"
    dead = root / "pytest-fixtures-dead"
    unknown = root / "pytest-fixtures-unknown"
    for area in (live, dead, unknown):
        area.mkdir()
        (area / "data").write_text("x", encoding="utf-8")
    (live / sweep.OWNER_FILE).write_text(sweep.owner_token(), encoding="ascii")
    (dead / sweep.OWNER_FILE).write_text(dead_token, encoding="ascii")
    monkeypatch.setattr(managed_temp, "cleanup_managed_temp", lambda area: __import__("shutil").rmtree(area))

    reclaimed = pytest_plugin.reclaim_stale_pytest_fixtures()

    assert reclaimed == [dead]
    assert live.exists() and unknown.exists() and not dead.exists()


@pytest.mark.timeout(150)
def test_parallel_worktrees_keep_and_release_their_pytest_fixtures(tmp_path: pathlib.Path) -> None:
    source = textwrap.dedent("""\
        import os
        import time
        from pathlib import Path

        def test_fixture(tmp_path):
            fixture = tmp_path / "data"
            fixture.write_text("fixture", encoding="utf-8")
            ready = Path(os.environ["FIXTURE_SIGNAL"])
            staged = ready.with_suffix(".pending")
            staged.write_text(str(fixture), encoding="utf-8")
            staged.replace(ready)
            deadline = time.monotonic() + 60
            while not ready.with_suffix(".release").exists():
                assert time.monotonic() < deadline
                time.sleep(0.05)
            assert fixture.read_text(encoding="utf-8") == "fixture"
        """)
    checkout = init_repository(tmp_path / "repo", files={"probe_test.py": source}, commit_message="試験")
    worktrees = (tmp_path / "left", tmp_path / "right")
    for worktree in worktrees:
        run_git(checkout, "worktree", "add", "--detach", str(worktree))
    temp_root = managed_temp.temp_root_path()
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", pytest_plugin.__name__, "."]

    @contextlib.contextmanager
    def active_fixture(worktree: pathlib.Path) -> Generator[pathlib.Path]:
        ready = worktree.with_suffix(".ready")
        release = ready.with_suffix(".release")
        ready.unlink(missing_ok=True)
        release.unlink(missing_ok=True)
        env = dict(
            os.environ,
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            PYTHONDONTWRITEBYTECODE="1",
            PYFLTR_CACHE_DIR=str(tmp_path / "pyfltr"),
            FIXTURE_SIGNAL=str(ready),
        )
        env[execution_slot.SLOTS_ENV] = str(execution_slot.DEFAULT_SLOTS)
        env.pop("PYTEST_ADDOPTS", None)
        with subprocess.Popen(
            argv, cwd=worktree, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8"
        ) as child:
            try:
                deadline = time.monotonic() + 30
                while (published := helpers.read_published(ready)) is None:
                    assert child.poll() is None, child.communicate()[0]
                    assert time.monotonic() < deadline, worktree
                    time.sleep(0.05)
                fixture = pathlib.Path(published)
                area = temp_root / fixture.relative_to(temp_root).parts[0]
                assert area.name.startswith("pytest-fixtures-")
                yield fixture
                release.touch()
                output, _ = child.communicate(timeout=30)
                assert child.returncode == 0 and "1 passed" in output, output
                assert not area.exists()
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()

    with active_fixture(worktrees[1]) as right:
        with active_fixture(worktrees[0]) as left:
            unused = managed_temp.create_managed_temp("fixture-unused")
            now = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=8)
            result = managed_temp.sweep_managed_temp(now=now, force=True)
            assert result.deleted == [unused] and not result.failed, result
            assert left != right
            assert left.read_text(encoding="utf-8") == right.read_text(encoding="utf-8") == "fixture"
        assert right.read_text(encoding="utf-8") == "fixture"
    for worktree in worktrees:
        run_git(checkout, "worktree", "remove", str(worktree))
