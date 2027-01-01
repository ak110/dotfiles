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


def _run_timeout_probe(
    tmp_path: pathlib.Path,
    filename: str,
    probe: str,
    *,
    default_timeout: str | None,
    floor: str | None = None,
    extra_args: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    (tmp_path / filename).write_text(probe, encoding="utf-8")
    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    environment.pop("PYTEST_TIMEOUT", None)
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    environment["COLUMNS"] = "200"
    if floor is not None:
        environment["PYTEST_TIMEOUT"] = floor
    timeout_args = (
        ("-p", "pytest_timeout", "-o", f"timeout={default_timeout}", "-o", "timeout_method=signal")
        if default_timeout is not None
        else ()
    )
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            *timeout_args,
            "-p",
            pytest_timeout_floor.__name__,
            "-o",
            "addopts=",
            *extra_args,
            "-q",
            "-rfE",
            filename,
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


@pytest.mark.skipif(os.name == "nt", reason="Windowsのスレッド方式は打ち切った値を出さずにプロセスを終える")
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
    result = _run_timeout_probe(tmp_path, "probe_test.py", _PROBE, default_timeout="1.2", floor=floor)
    output = result.stdout + result.stderr
    observed = dict(re.findall(r"FAILED probe_test\.py::(\w+) - Failed: Timeout \(>([0-9.]+)s\)", output))
    assert observed == expected, output
    assert "1 passed" in output, output


class _Config:
    def __init__(self, markexpr: str, timeout: float | None) -> None:
        self.option = type("Option", (), {"markexpr": markexpr, "timeout": timeout})()

    def getoption(self, name: str, default: object = None) -> object:
        return getattr(self.option, name, default)


_CONVERSATION = {"CLAUDE_CODE_SESSION_ID": "s"}


@pytest.mark.parametrize(
    ("markexpr", "option", "environ", "expected"),
    [
        ("browser", None, {}, 60.0),
        ("browser and not perf_controls", None, {}, 60.0),
        ("not browser", None, {}, None),
        ("", None, {}, None),
        ("browser", None, {"PYTEST_TIMEOUT": "90"}, None),
        ("browser", 5.0, {}, 5.0),
        ("", None, _CONVERSATION, 60.0),
        ("", None, {"CODEX_THREAD_ID": "t"}, 60.0),
        ("", None, {"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, 60.0),
        ("", None, {"AGENT_TOOLKIT_DELEGATED_SESSION": "0"}, None),
        ("", None, {**_CONVERSATION, "PYTEST_TIMEOUT": "90"}, None),
        ("", 5.0, _CONVERSATION, 5.0),
    ],
    ids=[
        "browser",
        "browser-expression",
        "not-browser",
        "no-marker",
        "environment",
        "option",
        "conversation",
        "codex-conversation",
        "delegated",
        "not-delegated",
        "conversation-environment",
        "conversation-option",
    ],
)
def test_lane_timeout_applies_to_browser_and_agent_conversation_unless_specified(
    markexpr: str, option: float | None, environ: dict[str, str], expected: float | None
) -> None:
    config = _Config(markexpr, option)
    pytest_timeout_floor.apply_lane_default(typing.cast(pytest.Config, config), environ)
    assert config.option.timeout == expected


@pytest.mark.skipif(os.name == "nt", reason="Windowsのスレッド方式は打ち切った値を出さずにプロセスを終える")
def test_cpu_limit_raises_timeout_floor_above_short_default(tmp_path: pathlib.Path) -> None:
    probe = textwrap.dedent("""\
        import time
        import pytest

        @pytest.mark.cpu_limit(0.25, reason="境界確認")
        def test_with_cpu_limit():
            time.sleep(30)

        @pytest.mark.cpu_limit(0.25, reason="無制限は保つ")
        @pytest.mark.timeout(0)
        def test_with_disabled_timeout():
            pass
    """)
    result = _run_timeout_probe(
        tmp_path,
        "probe_cpu_test.py",
        probe,
        default_timeout="0.2",
        extra_args=("-o", "markers=cpu_limit: test"),
    )
    output = result.stdout + result.stderr
    observed = dict(re.findall(r"FAILED probe_cpu_test\.py::(\w+) - Failed: Timeout \(>([0-9.]+)s\)", output))
    assert observed == {"test_with_cpu_limit": "1.0"}, output
    assert "1 passed" in output, output


def test_collection_skips_when_timeout_plugin_is_not_loaded(tmp_path: pathlib.Path) -> None:
    probe = textwrap.dedent("""\
        import pytest

        @pytest.mark.cpu_limit(0.25, reason="境界確認")
        def test_without_timeout_plugin():
            pass
    """)
    result = _run_timeout_probe(
        tmp_path,
        "probe_no_timeout_test.py",
        probe,
        default_timeout=None,
        extra_args=("-o", "markers=cpu_limit: test"),
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "1 passed" in output, output
