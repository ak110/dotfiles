import os
import pathlib
import re
import subprocess
import sys
import textwrap

import pytest

from agent_toolkit._testing import pytest_timeout_floor

_PROBE = textwrap.dedent("""\
    import time

    import pytest

    @pytest.mark.timeout(0.2)
    def test_short_marker():
        time.sleep(30)

    @pytest.mark.timeout(0.9)
    def test_long_marker():
        time.sleep(30)

    def test_unmarked():
        time.sleep(30)

    @pytest.mark.timeout(0)
    def test_disabled():
        pass
""")


@pytest.mark.skipif(os.name == "nt", reason="Windowsのthread方式は打ち切った値を出さずにプロセスを終える")
@pytest.mark.parametrize(
    ("floor", "expected"),
    [
        ("0.5", {"test_short_marker": "0.5", "test_long_marker": "0.9", "test_unmarked": "0.5"}),
        (None, {"test_short_marker": "0.2", "test_long_marker": "0.9", "test_unmarked": "1.2"}),
    ],
    ids=["environment-floor", "config-default"],
)
def test_environment_timeout_floors_shorter_markers_and_detects_hangs(
    tmp_path: pathlib.Path, floor: str | None, expected: dict[str, str]
) -> None:
    (tmp_path / "probe_test.py").write_text(_PROBE, encoding="utf-8")
    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    environment.pop("PYTEST_TIMEOUT", None)
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    environment["COLUMNS"] = "200"
    if floor is not None:
        environment["PYTEST_TIMEOUT"] = floor
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "pytest_timeout",
            "-p",
            pytest_timeout_floor.__name__,
            "-o",
            "addopts=",
            "-o",
            "timeout=1.2",
            "-o",
            "timeout_method=signal",
            "-q",
            "-rfE",
            "probe_test.py",
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    output = result.stdout + result.stderr
    observed = dict(re.findall(r"FAILED probe_test\.py::(\w+) - Failed: Timeout \(>([0-9.]+)s\)", output))
    assert observed == expected, output
    assert "1 passed" in output, output
