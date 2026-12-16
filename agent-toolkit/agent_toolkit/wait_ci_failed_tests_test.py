from __future__ import annotations

import pathlib
import subprocess
import threading
import time

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import wait_ci_failed_tests
from agent_toolkit._testing.wait_ci_support import _job, _run, _run_wait


def _wait_with_failed_jobs(
    log_dir: pathlib.Path, job_ids: list[int], fetch, *, total_timeout: float = 60.0, completed: bool = False
) -> int:
    jobs = [_job(name=f"job-{job_id}", conclusion="failure", db_id=job_id) for job_id in job_ids]
    run = _run(conclusion="failure") if completed else _run(status="in_progress", conclusion=None)
    with wait_ci_failed_tests.enabled(
        "owner/repository", lambda: log_dir, fetch, job_timeout=30.0, total_timeout=total_timeout
    ):
        return _run_wait(lambda _s: [run], registration_grace=100.0, job_list_fn=lambda _r: jobs)


_SAVED_LOGS = "各jobの`ログ:`に示した保存済みの全jobログの失敗箇所を読んで原因を調べる（取得済みのため取り直さない）"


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
    assert elapsed < 20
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


@pytest.mark.parametrize(
    ("completed", "exit_code"),
    [(False, wait_ci.EXIT_NEW_FAILURE), (True, wait_ci.EXIT_CI_FAILED)],
    ids=["early", "completed"],
)
def test_saved_logs_are_pointed_to_instead_of_fetched_again(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], completed: bool, exit_code: int
) -> None:
    log = "2026-12-08T00:00:01Z FAILED pkg/a_test.py::test_x - assert 0\n"
    assert _wait_with_failed_jobs(tmp_path, [10, 11], lambda _c, _t: log.encode(), completed=completed) == exit_code
    captured = capsys.readouterr()
    assert f"ログ: {tmp_path / 'job-10.log'}" in captured.out
    assert f"ログ: {tmp_path / 'job-11.log'}" in captured.out
    assert _SAVED_LOGS in captured.err
    assert "gh api" not in captured.err
    assert "gh run view" not in captured.err


_JOB_11_FETCH = "`gh api repos/owner/repository/actions/jobs/11/logs --allow-escape-sequences`"


def _fail_job_11(command, _timeout):
    if "jobs/11/logs" in " ".join(command):
        raise OSError("終了コード1: HTTP 502")
    return b"FAILED pkg/a_test.py::test_x\n"


@pytest.mark.parametrize("completed", [False, True], ids=["early", "completed"])
def test_only_unsaved_jobs_are_fetched_within_a_run(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], completed: bool
) -> None:
    _wait_with_failed_jobs(tmp_path, [10, 11], _fail_job_11, completed=completed)
    err = capsys.readouterr().err
    assert _SAVED_LOGS in err
    assert f"それ以外の失敗は次で取得する: {_JOB_11_FETCH}" in err
    assert "jobs/10/logs" not in err
    assert "gh run view" not in err


def _wait_with_runs(log_dir: pathlib.Path, runs: list[dict], jobs: dict[int, list[dict]], fetch) -> int:
    with wait_ci_failed_tests.enabled("owner/repository", lambda: log_dir, fetch):
        return _run_wait(lambda _s: runs, registration_grace=100.0, job_list_fn=lambda run: jobs[run["databaseId"]])


@pytest.mark.parametrize("completed", [False, True], ids=["early", "completed"])
def test_unsaved_job_of_another_run_is_fetched_by_its_id(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], completed: bool
) -> None:
    status = {"status": "completed", "conclusion": "failure"} if completed else {"status": "in_progress", "conclusion": None}
    runs = [_run(name="a", db_id=1, **status), _run(name="b", db_id=2, **status)]
    jobs = {
        1: [_job(name="job-10", conclusion="failure", db_id=10)],
        2: [_job(name="job-11", conclusion="failure", db_id=11)],
    }
    expected = wait_ci.EXIT_CI_FAILED if completed else wait_ci.EXIT_NEW_FAILURE
    assert _wait_with_runs(tmp_path, runs, jobs, _fail_job_11) == expected
    err = capsys.readouterr().err
    assert f"それ以外の失敗は次で取得する: {_JOB_11_FETCH}" in err
    assert "jobs/10/logs" not in err
    assert "gh run view" not in err


@pytest.mark.parametrize("completed", [False, True], ids=["early", "completed"])
def test_run_without_known_failed_job_is_queried_by_run(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], completed: bool
) -> None:
    run_b = _run(name="b", db_id=2, conclusion="startup_failure")
    run_a = (
        _run(name="a", db_id=1, conclusion="failure")
        if completed
        else _run(name="a", db_id=1, status="in_progress", conclusion=None)
    )
    jobs = {1: [_job(name="job-10", conclusion="failure", db_id=10)], 2: []}
    expected = wait_ci.EXIT_CI_FAILED if completed else wait_ci.EXIT_NEW_FAILURE
    assert _wait_with_runs(tmp_path, [run_a, run_b], jobs, _fail_job_11) == expected
    err = capsys.readouterr().err
    assert _SAVED_LOGS in err
    assert "それ以外の失敗は次で取得する: `gh run view 2 " in err
    assert "gh run view 1 " not in err
    assert "jobs/10/logs" not in err


def test_aggregate_job_shows_its_error_annotation(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = (
        "2026-12-08T01:51:15.9950626Z python3 scripts/ci_result.py\n"
        "2026-12-08T01:51:16.0266184Z ##[error]必須checkの依存jobが未成功です。依存jobのログを確認してください。\n"
        "2026-12-08T01:51:16.0287905Z ##[error]Process completed with exit code 1.\n"
    )
    assert _wait_with_failed_jobs(tmp_path, [10], lambda _c, _t: log.encode()) == wait_ci.EXIT_NEW_FAILURE
    out = capsys.readouterr().out
    assert "試験名を抜き出せなかった: ログにpytestの失敗の行（FAILED・ERROR）が無い" in out
    assert "  エラーの注記: 必須checkの依存jobが未成功です。依存jobのログを確認してください。" in out
    assert "Process completed" not in out


def test_extract_error_annotations_keeps_order_and_limit() -> None:
    log = "\n".join(["##[error]a", "##[error]b", "##[error]a", "##[error]c", "##[error]d", "##[warning]w"])
    assert wait_ci_failed_tests.extract_error_annotations(log) == ["a", "b", "c"]


def test_slow_multimegabyte_job_log_completes_within_default_timeout(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload_bytes = 4_751_272
    simulated_seconds = payload_bytes / (70 * 1024)
    seen_timeouts: list[float] = []

    def slow_fetch(_command, timeout: float) -> bytes:
        seen_timeouts.append(timeout)
        if timeout < simulated_seconds:
            raise subprocess.TimeoutExpired("gh", timeout)
        padding = "x" * 1024 + "\n"
        body = (padding * 4500) + "2026-12-15T02:20:00Z FAILED pkg/slow_test.py::test_timeout_case - AssertionError\n"
        return body.encode("utf-8")

    jobs = [_job(name="pytest-slow", conclusion="failure", db_id=42)]
    run = _run(status="in_progress", conclusion=None)
    with wait_ci_failed_tests.enabled("owner/repository", lambda: tmp_path, slow_fetch):
        code = _run_wait(lambda _s: [run], registration_grace=100.0, job_list_fn=lambda _r: jobs)

    assert code == wait_ci.EXIT_NEW_FAILURE
    assert seen_timeouts == [wait_ci_failed_tests.JOB_LOG_TIMEOUT]
    assert seen_timeouts[0] >= simulated_seconds
    captured = capsys.readouterr()
    assert "  失敗した試験: pkg/slow_test.py::test_timeout_case" in captured.out
    assert f"  ログ: {tmp_path / 'job-42.log'}" in captured.out
    assert (tmp_path / "job-42.log").is_file()


def test_exceeding_timeout_prints_complete_refetch_command(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    huge_bytes = 20 * 1024 * 1024
    simulated_seconds = huge_bytes / (70 * 1024)

    def too_slow(command, timeout: float) -> bytes:
        if timeout < simulated_seconds:
            raise subprocess.TimeoutExpired(command, timeout)
        return b"2026-12-15T02:20:00Z FAILED pkg/huge_test.py::test_x\n"

    jobs = [_job(name="pytest-huge", conclusion="failure", db_id=99)]
    run = _run(status="in_progress", conclusion=None)
    with wait_ci_failed_tests.enabled("owner/repository", lambda: tmp_path, too_slow):
        code = _run_wait(lambda _s: [run], registration_grace=100.0, job_list_fn=lambda _r: jobs)

    assert code == wait_ci.EXIT_NEW_FAILURE
    captured = capsys.readouterr()
    expected_cmd = "gh api repos/owner/repository/actions/jobs/99/logs --allow-escape-sequences"
    assert f"ログ取得が期限{wait_ci_failed_tests.JOB_LOG_TIMEOUT:.0f}秒内に終わらなかった" in captured.out
    assert f"`{expected_cmd}`" in captured.err
    # 出力されたコマンドをそのまま渡せば手入力を補わずにログを取得できる。  pyfltr: allow-comment
    refetched = too_slow(expected_cmd.split(), timeout=simulated_seconds + 1)
    assert wait_ci_failed_tests.extract_failed_tests(refetched.decode("utf-8")) == ["pkg/huge_test.py::test_x"]
