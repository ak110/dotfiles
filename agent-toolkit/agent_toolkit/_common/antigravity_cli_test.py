import sys

import pytest

from agent_toolkit._common import antigravity_cli, windows_job


@pytest.mark.parametrize(("windows", "expected"), [(True, "true"), (False, None)])
def test_launch_environment_disables_auto_update_only_on_windows(windows: bool, expected: str | None) -> None:
    original = {"PATH": "/bin", "AGY_CLI_DISABLE_AUTO_UPDATE": "1"} if windows else {"PATH": "/bin"}
    environment = antigravity_cli.launch_environment(original, windows=windows)
    assert environment.get("AGY_CLI_DISABLE_AUTO_UPDATE") == expected
    assert environment["PATH"] == "/bin"
    assert environment is not original


def test_launch_environment_follows_the_running_platform() -> None:
    environment = antigravity_cli.launch_environment({})
    assert ("AGY_CLI_DISABLE_AUTO_UPDATE" in environment) is (sys.platform == "win32")


@pytest.mark.parametrize(
    ("inherited", "launched"),
    [
        ("500K", "400000"),
        ("0.5m", "400000"),
        ("500000", "400000"),
        ("400K", "400K"),
        ("250K", "250K"),
        ("80%", "80%"),
        ("", ""),
        (None, None),
    ],
)
def test_launch_environment_caps_a_larger_inherited_auto_compact_value(inherited: str | None, launched: str | None) -> None:
    original = {} if inherited is None else {"AGY_CLI_AUTO_COMPACT_OVERRIDE": inherited}
    environment = antigravity_cli.launch_environment(original, windows=False)
    assert environment.get("AGY_CLI_AUTO_COMPACT_OVERRIDE") == launched


def test_launch_environment_adds_basic_grep_to_inherited_git_config_once() -> None:
    inherited = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}
    launched = antigravity_cli.launch_environment(inherited, windows=False)
    assert launched == {
        **inherited,
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_1": "grep.patternType",
        "GIT_CONFIG_VALUE_1": "basic",
    }
    assert antigravity_cli.launch_environment(launched, windows=False) == launched


def test_captured_launch_hides_the_console_only_on_windows() -> None:
    expected = windows_job.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    assert expected == antigravity_cli.CAPTURED_CREATIONFLAGS
