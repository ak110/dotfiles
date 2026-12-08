import os
import pathlib
import re
import subprocess
import sys
import textwrap
import typing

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


class _Config:
    def __init__(self, markexpr: str, timeout: float | None) -> None:
        self.option = type("Option", (), {"markexpr": markexpr, "timeout": timeout})()

    def getoption(self, name: str, default: object = None) -> object:
        return getattr(self.option, name, default)


@pytest.mark.parametrize(
    ("markexpr", "option", "environment", "expected"),
    [
        ("browser", None, None, 60.0),
        ("browser and not live_agents", None, None, 60.0),
        ("not browser", None, None, None),
        ("", None, None, None),
        ("browser", None, "90", None),
        ("browser", 5.0, None, 5.0),
    ],
    ids=["browser", "browser-expression", "not-browser", "no-marker", "environment", "option"],
)
def test_browser_selection_uses_lane_timeout_unless_specified(
    monkeypatch: pytest.MonkeyPatch, markexpr: str, option: float | None, environment: str | None, expected: float | None
) -> None:
    if environment is None:
        monkeypatch.delenv("PYTEST_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("PYTEST_TIMEOUT", environment)
    config = _Config(markexpr, option)
    pytest_timeout_floor.apply_browser_default(typing.cast(pytest.Config, config))
    assert config.option.timeout == expected
