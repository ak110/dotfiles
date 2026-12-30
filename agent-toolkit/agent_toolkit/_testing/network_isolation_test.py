import os
import pathlib
import sys
import types
from typing import Any, cast

import pytest

from agent_toolkit._testing import browser_evidence, browser_fonts, network_isolation, pytest_plugin
from agent_toolkit._testing.pytest_plugin_support import _run_child_pytest


def test_prefix_is_empty_outside_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(network_isolation.sys, "platform", "win32")

    assert network_isolation.prefix() == []


@pytest.mark.linux_vm
@pytest.mark.parametrize("workers", [0, 2])
def test_browser_run_sees_only_the_loopback(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, workers: int) -> None:
    monkeypatch.delenv(network_isolation.ISOLATED_ENV, raising=False)
    if not network_isolation.prefix():
        pytest.skip("この環境では非特権のネットワーク名前空間を作れない")
    fonts = browser_fonts.cache_root(pathlib.Path(os.environ["XDG_CACHE_HOME"]))
    fonts.mkdir(parents=True)
    (fonts / "complete").touch()
    (tmp_path / "network_test.py").write_text(
        "import pathlib, pytest\n"
        "from agent_toolkit._testing import network_isolation\n\n"
        "@pytest.mark.browser\n"
        "def test_probe():\n"
        "    lines = pathlib.Path('/proc/net/dev').read_text().splitlines()[2:]\n"
        "    assert {line.split(':')[0].strip() for line in lines} == {'lo'}\n"
        f"    assert network_isolation.host_uid() == '{os.geteuid()}'\n\n"
        "@pytest.mark.browser\n"
        "def test_fails():\n"
        "    assert False\n",
        encoding="utf-8",
    )
    arguments = ["-p", "xdist.plugin", "-n", str(workers)] if workers else []

    result = _run_child_pytest(tmp_path, "-m", "browser", *arguments, "network_test.py")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "1 failed, 1 passed" in result.stdout


@pytest.mark.parametrize(
    ("changed", "prepares_fonts", "relaunched"),
    [
        ({}, True, True),
        ({"markexpr": "browser or perf_controls"}, True, True),
        ({"markexpr": "not browser and not perf_controls"}, False, False),
        ({"markexpr": ""}, False, False),
        ({"collectonly": True}, False, False),
        ({"workerinput": {}}, False, False),
        ({"isolated": "1000"}, False, False),
        ({"called_from_program": True}, False, False),
        ({"prefix": []}, True, False),
        ({"prefix": [], "numprocesses": 0}, False, False),
        ({"prefix": [], "platform": "win32"}, False, False),
    ],
)
def test_only_the_outermost_browser_run_is_relaunched(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any], prepares_fonts: bool, relaunched: bool
) -> None:
    arguments = ["-m", "browser", "sample_test.py"]
    monkeypatch.setattr(sys, "platform", changed.get("platform", "linux"))
    monkeypatch.setattr(sys, "argv", ["program"] if changed.get("called_from_program") else ["pytest", *arguments])
    monkeypatch.setattr(sys, "orig_argv", ["python", "-X", "dev", "/venv/bin/pytest", *arguments])
    monkeypatch.setenv(network_isolation.ISOLATED_ENV, changed.get("isolated", ""))
    monkeypatch.setattr(network_isolation, "prefix", lambda: changed.get("prefix", ["/usr/bin/unshare", "-rn"]))
    monkeypatch.setattr(browser_evidence, "fonts_root", pathlib.Path)
    prepared: list[pathlib.Path] = []
    monkeypatch.setattr(browser_fonts, "ensure", prepared.append)
    launched: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(os, "execv", lambda path, argv: launched.append((path, argv)))
    config = types.SimpleNamespace(
        option=types.SimpleNamespace(
            markexpr=changed.get("markexpr", "browser"),
            collectonly=changed.get("collectonly", False),
            numprocesses=changed.get("numprocesses", 4),
        ),
        invocation_params=types.SimpleNamespace(args=tuple(arguments)),
        pluginmanager=types.SimpleNamespace(getplugin=lambda _name: None),
    )
    if "workerinput" in changed:
        config.workerinput = changed["workerinput"]

    pytest_plugin._isolate_browser_run(cast(pytest.Config, config))

    command = ["/usr/bin/unshare", "-rn", sys.executable, "-X", "dev", "/venv/bin/pytest", *arguments]
    assert launched == ([("/usr/bin/unshare", command)] if relaunched else [])
    assert prepared == ([pathlib.Path()] if prepares_fonts else [])


@pytest.mark.parametrize("prefix", [[], ["/usr/bin/unshare", "-rn"]])
def test_parallel_browser_run_stops_before_workers_when_fonts_fail(monkeypatch: pytest.MonkeyPatch, prefix: list[str]) -> None:
    def fail(_root: pathlib.Path) -> None:
        raise browser_fonts.FontFetchError("offline")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv(network_isolation.ISOLATED_ENV, raising=False)
    monkeypatch.setattr(network_isolation, "prefix", lambda: prefix)
    monkeypatch.setattr(browser_fonts, "ensure", fail)
    monkeypatch.setattr(os, "execv", lambda *_args: pytest.fail("フォント取得前に再起動した"))
    config = types.SimpleNamespace(
        option=types.SimpleNamespace(markexpr="browser", collectonly=False, numprocesses=4),
        invocation_params=types.SimpleNamespace(args=sys.argv[1:]),
        pluginmanager=types.SimpleNamespace(getplugin=lambda _name: None),
    )

    with pytest.raises(browser_fonts.FontFetchError, match="offline"):
        pytest_plugin._isolate_browser_run(cast(pytest.Config, config))
