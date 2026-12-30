import pathlib
from typing import Any

import filelock
import pytest
from agent_toolkit._testing.sys_path import temporary_sys_path

from pytools._internal import sync_report

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402
    import update_dotfiles_runtime  # noqa: E402
    import update_dotfiles_stages  # noqa: E402
    from update_dotfiles_test_helpers import _isolate_update_reports as _isolate_update_reports  # noqa: E402

pytestmark = pytest.mark.windows


@pytest.fixture(name="running")
def _running(sync_report_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> dict[str, object]:
    del sync_report_path
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    monkeypatch.setattr(update_dotfiles, "_run_post_update", lambda _no_sudo: 0)
    sync_report.write_start("A", "t0")
    return sync_report.read()


def test_update_that_gives_up_waiting_keeps_the_running_record(
    monkeypatch: pytest.MonkeyPatch, running: dict[str, object]
) -> None:
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_TIMEOUT_SEC", 0.0)
    with filelock.FileLock(str(update_dotfiles_runtime.LOCK_PATH), preserve_lock_file=True):
        assert update_dotfiles.main([]) == 1

    assert sync_report.read() == running


def test_waiting_update_records_its_start_after_the_running_one_finishes(
    monkeypatch: pytest.MonkeyPatch, running: dict[str, object]
) -> None:
    acquire = filelock.FileLock.acquire
    seen: list[dict[str, object]] = []

    def wait_for_the_running_update(lock: Any, timeout: float | None = None, **kwargs: Any) -> Any:
        if lock.lock_file != str(update_dotfiles_runtime.LOCK_PATH):
            return acquire(lock, timeout, **kwargs)
        if timeout == 0:
            raise filelock.Timeout(lock.lock_file)
        seen.append(sync_report.read())
        sync_report.write_finish(
            "A", status="failed", exit_code=1, failed_stage="git pull", stderr_tail="失敗", finished_at="t1"
        )
        seen.append(sync_report.read())
        return acquire(lock, timeout, **kwargs)

    monkeypatch.setattr(filelock.FileLock, "acquire", wait_for_the_running_update)

    def run_stages(*_args: object, **_kwargs: object) -> int:
        seen.append(sync_report.read())
        return 0

    monkeypatch.setattr(update_dotfiles_stages, "run_stages", run_stages)

    assert update_dotfiles.main([]) == 0

    assert seen[0] == running
    assert (seen[1]["run_id"], seen[1]["started_at"], seen[1]["status"]) == ("A", "t0", "failed")
    assert seen[2]["status"] == "running"
    assert seen[2]["run_id"] != "A"
    assert (sync_report.read()["run_id"], sync_report.read()["status"]) == (seen[2]["run_id"], "succeeded")


@pytest.mark.usefixtures("running")
def test_late_finish_does_not_replace_the_next_running_update() -> None:
    sync_report.write_start("B", "t1")

    sync_report.write_finish("A", status="succeeded", exit_code=0, failed_stage=None, stderr_tail=None, finished_at="t2")

    assert (sync_report.read()["run_id"], sync_report.read()["status"]) == ("B", "running")


def test_late_post_apply_preserves_running_update(running: dict[str, object]) -> None:
    report = sync_report.PostApplyReport(updated=1, skipped=0, failed=0, failed_steps=[], notices=[])
    sync_report.write_post_apply("B", report)
    assert sync_report.read() == running
    sync_report.write_post_apply("A", report)
    assert sync_report.read() == {**running, "post_apply": report}


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize("late_write", ["finish", "post_apply"])
@pytest.mark.usefixtures("running")
def test_late_writes_preserve_completed_update(exit_code: int, late_write: str) -> None:
    sync_report.write_finish(
        "A",
        status="succeeded" if exit_code == 0 else "failed",
        exit_code=exit_code,
        failed_stage=None if exit_code == 0 else "git pull",
        stderr_tail=None,
        finished_at="t1",
    )
    completed = sync_report.read()
    assert completed["exit_code"] == exit_code
    if late_write == "finish":
        sync_report.write_finish("B", status="failed", exit_code=1, failed_stage="lock", stderr_tail=None, finished_at="t2")
    else:
        report = sync_report.PostApplyReport(updated=1, skipped=0, failed=0, failed_steps=[], notices=[])
        sync_report.write_post_apply("B", report)
    assert sync_report.read() == completed
