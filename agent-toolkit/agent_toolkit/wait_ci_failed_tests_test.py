from __future__ import annotations

import pathlib
import subprocess
import threading
import time

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import wait_ci_failed_tests
from agent_toolkit._testing.wait_ci_support import _job, _run, _run_wait


def _wait_with_failed_jobs(log_dir: pathlib.Path, job_ids: list[int], fetch, *, total_timeout: float = 60.0) -> int:
    jobs = [_job(name=f"job-{job_id}", conclusion="failure", db_id=job_id) for job_id in job_ids]
    with wait_ci_failed_tests.enabled(
        "owner/repository", lambda: log_dir, fetch, job_timeout=30.0, total_timeout=total_timeout
    ):
        return _run_wait(
            lambda _s: [_run(status="in_progress", conclusion=None)], registration_grace=100.0, job_list_fn=lambda _r: jobs
        )


def test_log_fetch_failure_keeps_early_exit(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    def fail(_command, _timeout):
        raise OSError("終了コード1: HTTP 502")

    assert _wait_with_failed_jobs(tmp_path, [10], fail) == wait_ci.EXIT_NEW_FAILURE
    captured = capsys.readouterr()
    assert "job job-10: failure" in captured.out
    assert "試験名を抜き出せなかった: ログ取得に失敗した: 終了コード1: HTTP 502" in captured.out
    assert "gh api repos/owner/repository/actions/jobs/10/logs" in captured.err
    assert not (tmp_path / "job-10.log").exists()


@pytest.mark.parametrize("job_ids", [[10], [10, 11, 12]], ids=["single", "multiple"])
def test_unresponsive_log_api_returns_within_total_deadline(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], job_ids: list[int]
) -> None:
    release = threading.Event()

    def hang(_command, _timeout):
        release.wait(30)
        raise subprocess.TimeoutExpired("gh", 30)

    started = time.monotonic()
    try:
        assert _wait_with_failed_jobs(tmp_path, job_ids, hang, total_timeout=0.5) == wait_ci.EXIT_NEW_FAILURE
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert elapsed < 5
    out = capsys.readouterr().out
    for job_id in job_ids:
        assert f"job job-{job_id}: failure" in out
    assert out.count("失敗した試験: 未取得") == len(job_ids)


def test_job_timeout_is_reported_as_not_fetched(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    def expire(_command, timeout):
        raise subprocess.TimeoutExpired("gh", timeout)

    assert _wait_with_failed_jobs(tmp_path, [10], expire) == wait_ci.EXIT_NEW_FAILURE
    assert "失敗した試験: 未取得（試験名を抜き出せなかった: ログ取得が期限30秒内に終わらなかった）" in capsys.readouterr().out


def test_job_without_pytest_summary_is_not_guessed(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = (
        "2026-12-08T00:00:00Z [gw2] [ 94%] FAILED pkg/a_test.py::test_x\n"
        "2026-12-08T00:00:01Z Error: Process completed with exit code 1.\n"
    )
    assert _wait_with_failed_jobs(tmp_path, [10], lambda _c, _t: log.encode()) == wait_ci.EXIT_NEW_FAILURE
    out = capsys.readouterr().out
    assert "試験名を抜き出せなかった: ログにpytestの失敗の行（FAILED・ERROR）が無い" in out
    assert f"ログ: {tmp_path / 'job-10.log'}" in out


def test_extract_failed_tests_reads_summary_lines_only() -> None:
    log = "\n".join(
        [
            "2026-12-07T21:38:05.3441999Z [gw2] [ 94%] FAILED pkg/a_test.py::test_x[True-## a]",
            "2026-12-07T21:39:04.8003027Z FAILED pkg/a_test.py::test_x[True-## a] - AssertionError: 失敗",
            "2026-12-07T21:39:04.8003027Z ERROR pkg/b_test.py - ImportError: x",
            "2026-12-07T21:39:04.8003027Z FAILED pkg/c_test.py::TestC::test_y",
            "FAILED test_delimiter.py::test_delimiter[actual - expected] - assert 0 == 1",
            "FAILED test_delimiter.py::test_end[a - b]",
            "2026-12-07T21:39:05.0000000Z ERROR: Process completed with exit code 1.",
        ]
    )
    assert wait_ci_failed_tests.extract_failed_tests(log) == [
        "pkg/a_test.py::test_x[True-## a]",
        "pkg/b_test.py",
        "pkg/c_test.py::TestC::test_y",
        "test_delimiter.py::test_delimiter[actual - expected]",
        "test_delimiter.py::test_end[a - b]",
    ]
