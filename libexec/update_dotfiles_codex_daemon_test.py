import pathlib
import subprocess

import pytest
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402
    import update_dotfiles_runtime  # noqa: E402
    from update_dotfiles_test_helpers import (  # noqa: E402
        _DAEMON,
        _DAEMON_HELPER,
        _UPDATE_LOOP,
        UPDATE_FIXTURES,
        _fake_popen,
        _fake_run,
    )

    from pytools._internal import codex_processes  # noqa: E402

globals().update(UPDATE_FIXTURES)


@pytest.mark.parametrize("apply_code", [0, 1])
def test_chezmoi_apply_does_not_control_running_daemon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, apply_code: int
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: (_DAEMON, _DAEMON_HELPER, _UPDATE_LOOP))
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "locks" / "update-dotfiles.lock")
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(subprocess, "run", _fake_run({"apply": apply_code}, calls, stdout_by_command={"diff": "apply change"}))

    assert update_dotfiles.main() == apply_code
    assert ["chezmoi", "apply", "--force"] in calls
    assert all(call[1:3] != ["app-server", "daemon"] for call in calls)
