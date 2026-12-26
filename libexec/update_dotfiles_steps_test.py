import os
import pathlib
import subprocess
import sys
import time
from typing import cast

import psutil
import pytest
from agent_toolkit._testing import helpers, late_descendant
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402
    import update_dotfiles_runtime  # noqa: E402
    import update_dotfiles_stages  # noqa: E402
    from update_dotfiles_test_helpers import (  # noqa: E402
        _INTERLEAVED_CHILD_CODE,
        _fake_run,
    )
    from update_dotfiles_test_helpers import _isolate_update_reports as _isolate_update_reports  # noqa: E402
    from update_dotfiles_test_helpers import _logs_environment as _logs_environment  # noqa: E402
    from update_dotfiles_test_helpers import _no_codex_processes as _no_codex_processes  # noqa: E402
    from update_dotfiles_test_helpers import _own_git_process_scan as _own_git_process_scan  # noqa: E402
    from update_dotfiles_test_helpers import _real_stash_runtime as _real_stash_runtime  # noqa: E402
    from update_dotfiles_test_helpers import _separate_git_recovery as _separate_git_recovery  # noqa: E402
    from update_dotfiles_test_helpers import _skip_agent_toolkit_prepare as _skip_agent_toolkit_prepare  # noqa: E402


def test_run_step_passes_declared_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts: list[float | None] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        timeouts.append(cast(float | None, kwargs["timeout"]))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    for stage in update_dotfiles_stages.STAGES:
        if stage.where == "executor" and stage.name.startswith("chezmoi"):
            assert update_dotfiles._run_step(1, 1, stage.name, ["chezmoi", "x"], timeout=stage.timeout_sec)[0] == 0
            assert timeouts[-1] == stage.timeout_sec
            assert stage.timeout_sec is not None
    assert update_dotfiles._run_step(1, 1, "test", ["chezmoi", "x"])[0] == 0
    assert timeouts[-1] is None


def test_run_step_passes_stage_deadline_only_when_requested() -> None:
    code = "import os; print(os.environ.get('UPDATE_DOTFILES_STAGE_DEADLINE', ''))"
    before = time.time()
    _, given = update_dotfiles._run_step(
        1, 1, "apply", [sys.executable, "-c", code], capture=True, timeout=600, pass_deadline=True
    )
    assert before + 600 <= float(given) <= time.time() + 600
    assert not update_dotfiles._run_step(1, 1, "init", [sys.executable, "-c", code], capture=True, timeout=600)[1].strip()


def test_run_step_timeout_kills_descendants_and_fails(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "grandchild.pid"
    release = tmp_path / "grandchild.release"
    grandchild_code = (
        f"import os,pathlib; pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); {late_descendant.held_source(release)}"
    )
    code = f"import subprocess, sys, time\np = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}])\ntime.sleep(60)\n"
    update_dotfiles_runtime.last_step_timed_out = False
    helpers.start_timeout_when_ready(monkeypatch, release.with_suffix(".ready"))
    try:
        returncode, _ = update_dotfiles._run_step(1, 1, "slow", [sys.executable, "-c", code], timeout=0.1)
        assert returncode == 1
        assert update_dotfiles_runtime.last_step_timed_out is True
        grandchild = int(marker.read_text(encoding="utf-8"))
        assert not psutil.pid_exists(grandchild) or psutil.Process(grandchild).status() == psutil.STATUS_ZOMBIE
    finally:
        release.touch()


def test_run_step_disables_mise_auto_install(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    environments: list[dict[str, str]] = []
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls, environments=environments))

    returncode, _output = update_dotfiles._run_step(2, 4, "test", ["chezmoi", "init"])

    assert returncode == 0
    assert environments[0]["MISE_AUTO_INSTALL"] == "0"


def test_run_step_decodes_captured_output_as_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    encodings: list[str | None] = []
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls, encodings=encodings))

    returncode, _output = update_dotfiles._run_step(
        3,
        4,
        "test",
        ["chezmoi", "status"],
        capture=True,
    )

    assert returncode == 0
    assert encodings == ["utf-8"]


def test_run_step_decodes_utf8_bytes(capsys: pytest.CaptureFixture[str]) -> None:
    code = "import sys; sys.stdout.buffer.write('日本語—'.encode('utf-8')); sys.stderr.buffer.write('警告—'.encode('utf-8'))"

    returncode, output = update_dotfiles._run_step(
        3,
        4,
        "test",
        [sys.executable, "-c", code],
        capture=True,
    )

    assert returncode == 0
    assert output == "日本語—"
    assert capsys.readouterr().err == "警告—"


@pytest.mark.parametrize("exit_code", [0, 7])
def test_run_step_preserves_exit_and_non_utf8_diagnostic(capsys: pytest.CaptureFixture[str], exit_code: int) -> None:
    code = "import sys; sys.stderr.buffer.write(b'diagnostic: \\x93'); sys.exit(int(sys.argv[1]))"

    returncode, output = update_dotfiles._run_step(3, 4, "test", [sys.executable, "-c", code, str(exit_code)], capture=True)

    assert returncode == exit_code
    assert output == ""
    assert "diagnostic: �" in capsys.readouterr().err
    assert update_dotfiles_runtime.last_stderr_tail == "diagnostic: �"


@pytest.mark.parametrize("exit_code", [0, 4])
def test_run_step_streams_interleaved_child_output_in_write_order(capfd: pytest.CaptureFixture[str], exit_code: int) -> None:

    returncode, output = update_dotfiles._run_step(
        3, 5, "chezmoi apply", [sys.executable, "-c", _INTERLEAVED_CHILD_CODE, str(exit_code)]
    )

    captured = capfd.readouterr()
    assert returncode == exit_code
    assert output == ""
    assert captured.out.splitlines() == ["=== [3/5] chezmoi apply ===", "out1", "out2"]
    assert captured.err.splitlines() == ["err1", "err2"]
    assert update_dotfiles_runtime.last_stderr_tail is None


def test_child_env_preserves_existing_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UPDATE_DOTFILES_TEST_SENTINEL", "preserved")

    environment = update_dotfiles_runtime.child_env()

    assert environment["UPDATE_DOTFILES_TEST_SENTINEL"] == "preserved"
    assert environment["MISE_AUTO_INSTALL"] == "0"
    assert str(pathlib.Path.home() / ".local" / "bin") in environment["PATH"].split(os.pathsep)


def test_inherited_streams_preserve_combined_write_order() -> None:
    code = (
        "import sys, update_dotfiles; "
        f"rc, _ = update_dotfiles._run_step(3, 5, 'apply', [sys.executable, '-c', {_INTERLEAVED_CHILD_CODE!r}, '4']); "
        "raise SystemExit(rc)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=pathlib.Path(__file__).resolve().parent,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 4
    assert result.stdout.splitlines() == ["=== [3/5] apply ===", "out1", "err1", "out2", "err2"]
