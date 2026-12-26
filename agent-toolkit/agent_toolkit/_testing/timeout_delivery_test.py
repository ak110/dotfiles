import pathlib
import sys
import xml.etree.ElementTree as ET

import pytest

from agent_toolkit._testing.pytest_plugin_support import _run_child_pytest

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="pytest-timeoutのシグナル方式はPOSIXだけで使われる"),
    pytest.mark.timeout(60),
]

_SLOW_SEND = """
import time
from execnet import gateway_base

original = gateway_base.Channel.send
delayed = set()

def send(self, item):
    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], dict):
        name, values = item
        report = values.get("data", values)
        when = report["when"] if name == "testreport" else name
        if report.get("nodeid") == f"{when}_test.py::test_target" and when not in delayed:
            delayed.add(when)
            time.sleep(1.5)
    original(self, item)

gateway_base.Channel.send = send
"""


def _run(tmp_path: pathlib.Path, modules: dict[str, str]) -> tuple[str, dict[str, dict[str, list[str]]]]:
    """場合ごとに子のpytestを起動すると、起動だけで1回に約1.5秒かかるため、場合をファイルに分けて1回で動かす。
    pyfltr: allow-comment(判断の理由)
    """
    for name, tests in modules.items():
        (tmp_path / f"{name}_test.py").write_text(tests, encoding="utf-8")
    parallel = ["-p", "xdist.plugin", "-n", "3", "--maxprocesses=3", "--dist=loadfile"]
    arguments = [*parallel, "-p", "pytest_timeout", "--timeout=1", "--maxfail=0", "--junitxml=result.xml"]
    result = _run_child_pytest(tmp_path, *arguments, *(f"{name}_test.py" for name in modules))
    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, output
    assert "INTERNALERROR" not in output
    problems: dict[str, dict[str, list[str]]] = {name: {} for name in modules}
    for case in ET.parse(tmp_path / "result.xml").iter("testcase"):
        found = problems[case.attrib["classname"].removesuffix("_test")].setdefault(case.attrib["name"], [])
        found.extend(child.attrib["message"] for child in case if child.tag in ("failure", "error"))
    return output, problems


def test_timeout_while_sending_fails_only_that_test(tmp_path: pathlib.Path) -> None:
    (tmp_path / "conftest.py").write_text(_SLOW_SEND, encoding="utf-8")
    output, modules = _run(
        tmp_path,
        {
            when: "import pathlib, pytest\n"
            "@pytest.fixture\n"
            "def resource():\n"
            "    yield\n"
            f"    pathlib.Path('{when}-released').touch()\n"
            "def test_target(resource): pass\n"
            f"def test_next(): assert pathlib.Path('{when}-released').exists() == {when != 'logstart'}\n"
            for when in ("logstart", "setup", "call", "teardown", "logfinish")
        },
    )
    for when, problems in modules.items():
        assert problems["test_next"] == [], f"{when}: {output}"
        (message,) = problems["test_target"]
        assert "Timeout (>1.0s)" in message, f"{when}: {output}"


def test_timeout_inside_a_phase_is_reported_once(tmp_path: pathlib.Path) -> None:
    output, modules = _run(
        tmp_path,
        {
            phase: "import time, pytest\n"
            "@pytest.fixture\n"
            "def resource():\n"
            f"    time.sleep({2 if phase == 'setup' else 0})\n"
            "    yield\n"
            f"    time.sleep({2 if phase == 'teardown' else 0})\n"
            f"def test_target(resource): time.sleep({2 if phase == 'call' else 0})\n"
            "def test_next(): pass\n"
            for phase in ("setup", "call", "teardown")
        },
    )
    for phase, problems in modules.items():
        assert problems["test_next"] == [], f"{phase}: {output}"
        (message,) = problems["test_target"]
        assert "Timeout (>1.0s)" in message, f"{phase}: {output}"


def test_cleanup_that_never_ends_after_a_failure_is_stopped(tmp_path: pathlib.Path) -> None:
    output, modules = _run(
        tmp_path,
        {
            name: "import threading, time, pytest\n"
            "def stuck():\n"
            "    try:\n"
            "        time.sleep(2)\n"
            "    finally:\n"
            "        threading.Event().wait()\n"
            "@pytest.fixture\n"
            "def resource():\n"
            "    yield\n"
            "    threading.Event().wait()\n"
            f"def test_target(resource): {body}\n"
            "def test_next(): pass\n"
            for name, body in {"failed": "assert False", "slow": "time.sleep(2)", "stuck": "stuck()"}.items()
        },
    )
    for name, problems in modules.items():
        assert problems["test_next"] == [], f"{name}: {output}"
        assert len(problems["test_target"]) == 2, f"{name}: {output}"
        assert "Timeout (>1.0s)" in problems["test_target"][-1], f"{name}: {output}"


@pytest.mark.parametrize(("body", "returncode"), [("assert False", 1), ("time.sleep(2)", 1), ("pass", 0)])
def test_run_ends_even_if_a_failed_test_leaves_a_waiting_thread(tmp_path: pathlib.Path, body: str, returncode: int) -> None:
    (tmp_path / "thread_probe_test.py").write_text(
        "import atexit, threading, time\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        "def test_target():\n"
        "    release = threading.Event()\n"
        "    atexit.register(print, '片付けた')\n"
        "    ThreadPoolExecutor(1, 'pool').submit(release.wait)\n"
        "    threading.Thread(target=release.wait, name='worker').start()\n"
        f"    {body}\n"
        "    release.set()\n",
        encoding="utf-8",
    )
    arguments = ["-n", "0", "-p", "xdist.plugin", "-p", "pytest_timeout", "--timeout=1", "-s"]
    result = _run_child_pytest(tmp_path, *arguments, "thread_probe_test.py")
    output = result.stdout + result.stderr
    assert result.returncode == returncode, output
    assert "片付けた" in result.stdout
    if returncode:
        assert "FAILED thread_probe_test.py::test_target" in result.stdout, output
        assert "残ったスレッドを待たずに終了する: pool_0, worker" in result.stderr
    else:
        assert "残ったスレッド" not in output
