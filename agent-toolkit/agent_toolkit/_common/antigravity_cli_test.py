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


def test_captured_launch_hides_the_console_only_on_windows() -> None:
    expected = windows_job.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    assert expected == antigravity_cli.CAPTURED_CREATIONFLAGS
