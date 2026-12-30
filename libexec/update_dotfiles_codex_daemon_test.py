import pathlib

import pytest
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402
    from update_dotfiles_test_helpers import (  # noqa: E402
        _DAEMON,
        _DAEMON_HELPER,
        _UPDATE_LOOP,
        UPDATE_FIXTURES,
        _fake_commands,
    )

    from pytools._internal import codex_processes  # noqa: E402

globals().update(UPDATE_FIXTURES)


@pytest.mark.parametrize("apply_code", [0, 1])
def test_chezmoi_apply_does_not_control_running_daemon(monkeypatch: pytest.MonkeyPatch, apply_code: int) -> None:
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: (_DAEMON, _DAEMON_HELPER, _UPDATE_LOOP))
    calls = _fake_commands(monkeypatch, {"apply": apply_code}, stdout_by_command={"diff": "apply change"})

    assert update_dotfiles.main() == apply_code
    assert ["chezmoi", "apply", "--force"] in calls
    assert all(call[1:3] != ["app-server", "daemon"] for call in calls)
