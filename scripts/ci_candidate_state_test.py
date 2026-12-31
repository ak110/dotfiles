import json
import os
import pathlib
import time
import typing

import ci_candidate
import pytest
from agent_toolkit import wait_ci
from agent_toolkit._atk import ci_expiry
from agent_toolkit._common import unused_locks
from agent_toolkit._testing.git_repository import commit_all, git_output, init_bare_repository, init_repository


@pytest.fixture(name="candidate")
def _candidate(tmp_path, monkeypatch):
    origin = init_bare_repository(tmp_path / "origin.git")
    repo = init_repository(tmp_path / "repo", origin=str(origin), commit_message="候補")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")
    monkeypatch.setattr(ci_candidate, "_runs", lambda *_args: [])
    monkeypatch.setattr(ci_candidate, "_waiting_priority", lambda *_args: None)
    return git_output(repo, "rev-parse", "HEAD")


def _verify(prefix):
    return ci_candidate.verify(None, prefix=prefix, timeout=60, local_check=False, check_previous_failures=False)


@pytest.mark.parametrize(("first", "second"), [("ci-lane/", "ci-candidate/"), ("ci-candidate/", "ci-lane/")])
@pytest.mark.parametrize(
    ("initial", "cached"), [(wait_ci.EXIT_TIMEOUT, True), (wait_ci.EXIT_TIMEOUT, False), (wait_ci.EXIT_CI_FAILED, False)]
)
def test_other_prefix_success_preserves_late_failures(candidate, monkeypatch, capsys, first, second, initial, cached):
    def verify(prefix):
        return ci_candidate.verify(None, prefix=prefix, timeout=60, local_check=False)

    results = iter([initial, 0, 0])
    jobs = []

    def wait(argv):
        if argv[0] == "--write-baseline":
            return 0
        result = next(results)
        if result == wait_ci.EXIT_CI_FAILED:
            jobs.append({"databaseId": 100, "name": "early-job", "conclusion": "failure"})
            logs = ci_candidate._logs_dir(first, candidate)
            logs.mkdir(parents=True)
            (logs / "job-100.log").write_text("FAILED a_test.py::test_a", encoding="utf-8")
        return result

    def runs(_repo, prefix, sha):
        if sha != candidate:
            return []
        if prefix == second and cached:
            return [{"status": "completed", "conclusion": "success", "url": "cached"}]
        return [{"databaseId": 7}] if prefix == first and jobs else []

    monkeypatch.setattr(wait_ci, "main", wait)
    monkeypatch.setattr(ci_candidate, "_runs", runs)
    monkeypatch.setattr(ci_candidate, "_fetch_run_jobs", lambda _repo, number: {"jobs": jobs} if number == 7 else {})
    monkeypatch.setattr(ci_candidate.ci_failure_details.wait_ci_failed_tests, "fetch_with_gh", lambda *_args: b"")
    assert verify(first) == initial
    assert verify(second) == 0
    jobs.append({"databaseId": 101, "name": "late-job", "conclusion": "failure"})
    pathlib.Path("file").write_text("修正", encoding="utf-8")
    commit_all(pathlib.Path.cwd(), "修正")
    capsys.readouterr()
    assert verify(second) == wait_ci.EXIT_CI_FAILED
    output = capsys.readouterr().out
    assert "late-job" in output and "early-job" not in output
    assert verify(second) == 0


@pytest.mark.parametrize(("first", "second"), [("ci-lane/", "ci-candidate/"), ("ci-candidate/", "ci-lane/")])
def test_resuming_baseline_after_other_ci_finished(candidate, monkeypatch, first, second):
    results = iter([wait_ci.EXIT_TIMEOUT, 0, 0])
    seen = []

    def wait(argv):
        path = pathlib.Path(argv[1])
        if argv[0] == "--write-baseline":
            path.write_text(argv[argv.index("--ref") + 1], encoding="utf-8")
            return 0
        assert argv[0] == "--baseline"
        seen.append(path.read_text(encoding="utf-8"))
        return next(results)

    monkeypatch.setattr(wait_ci, "main", wait)
    assert _verify(first) == wait_ci.EXIT_TIMEOUT
    assert _verify(second) == 0
    assert _verify(first) == 0
    assert seen[0] == seen[2] and seen[0] != seen[1]


@pytest.mark.parametrize("broken", [b"{", b"[]", b'{"run":7}', b'{"run":7,"attempt":"2"}', b"\xff"])
def test_rerun_recovers_and_only_removes_own_marker(candidate, monkeypatch, broken):
    runs = {"ci-lane/": 7, "ci-candidate/": 8}
    pending = {7}
    requests = []

    def listing(_repo, prefix, _sha):
        return [{"databaseId": runs[prefix], "attempt": 1, "status": "completed", "conclusion": "failure", "url": "url"}]

    def settled(_repo, number, attempt, _deadline):
        if attempt == 1:
            return {"attempt": 1, "conclusion": "failure", "url": "url"}
        if number in pending:
            pending.remove(number)
            return None
        return {"attempt": attempt, "conclusion": "success", "url": "url"}

    command = ci_candidate._run

    def run(*args: typing.Any, **kwargs: typing.Any):
        if args[:3] == ("gh", "run", "rerun"):
            requests.append(args[3])
            return ""
        return command(*args, **kwargs)

    monkeypatch.setattr(ci_candidate, "_runs", listing)
    monkeypatch.setattr(ci_candidate, "_settled", settled)
    monkeypatch.setattr(ci_candidate, "_run", run)
    marker = ci_candidate._baseline("ci-lane/", candidate).with_suffix(".rerun.json")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(broken)
    replace = ci_candidate.atomic_file.replace_file
    previous = []

    def observe(source, destination):
        if destination == marker:
            previous.append(marker.read_bytes())
        replace(source, destination)

    monkeypatch.setattr(ci_candidate.atomic_file, "replace_file", observe)
    assert _verify("ci-lane/") == wait_ci.EXIT_TIMEOUT
    assert previous == [broken]
    assert _verify("ci-candidate/") == 0
    record = json.loads(marker.read_bytes())
    assert (record["run"], record["attempt"], record["worktree"]) == (7, 2, str(pathlib.Path.cwd()))
    assert _verify("ci-lane/") == 0
    assert requests == ["7", "8"]
    assert not marker.exists()


@pytest.mark.parametrize(("first", "second"), [("ci-lane/", "ci-candidate/"), ("ci-candidate/", "ci-lane/")])
@pytest.mark.parametrize("update", ["pending", "repushed", "failure", "success"])
@pytest.mark.usefixtures("candidate")
def test_reporting_old_jobs_preserves_concurrent_result(monkeypatch, first, second, update):
    old = "a" * 40
    new = old if update == "repushed" else "b" * 40
    runs = {old: 7}
    jobs = {7: [{"databaseId": 101, "conclusion": "failure"}], 8: [{"databaseId": 201, "conclusion": "failure"}]}
    shown = []

    def listing(_repo, prefix, sha):
        return [{"databaseId": runs[sha]}] if prefix == first and sha in runs else []

    def show(repository, prefix, sha, unseen):
        shown.append((prefix, sha, [job["databaseId"] for job in unseen]))
        if len(shown) == 1:
            runs[new] = 8
            if update == "success":
                ci_candidate._record_success(new, first)
            elif update == "failure":
                logs = ci_candidate._logs_dir(first, new)
                logs.mkdir(parents=True)
                (logs / "job-201.log").write_text("FAILED a_test.py::test_a", encoding="utf-8")
                ci_candidate._record_last_failure(repository, first, new)
            else:
                ci_candidate._record_pending_run(first, new)
        return {job["databaseId"] for job in unseen}

    monkeypatch.setattr(ci_candidate, "_runs", listing)
    monkeypatch.setattr(ci_candidate, "_fetch_run_jobs", lambda _repo, number: {"jobs": jobs[number]})
    monkeypatch.setattr(ci_candidate, "_show_failed_jobs", show)
    ci_candidate._record_pending_run(first, old)
    assert ci_candidate.verify(None, prefix=second, timeout=0) == wait_ci.EXIT_CI_FAILED
    assert shown == [(first, old, [101])]
    jobs[7].append({"databaseId": 102, "conclusion": "failure"})
    jobs[8].append({"databaseId": 202, "conclusion": "failure"})
    result = ci_candidate.verify(None, prefix=second, timeout=0, local_check=False)
    if update == "success":
        assert result == wait_ci.EXIT_TIMEOUT
        assert len(shown) == 1
    else:
        assert result == wait_ci.EXIT_CI_FAILED
        assert shown[1] == (first, new, [202] if update == "failure" else [201, 202])


@pytest.mark.parametrize("prefix", ["ci-lane/", "ci-candidate/"])
@pytest.mark.parametrize("pending", [True, False])
def test_failure_record_and_lock_expire_after_worktree_is_gone(candidate, monkeypatch, tmp_path, prefix, pending):
    if pending:
        ci_candidate._record_pending_run(prefix, candidate)
    else:
        monkeypatch.setattr(ci_candidate, "_runs", lambda *_args: [{"databaseId": 7}])
        monkeypatch.setattr(ci_candidate, "_fetch_run_jobs", lambda *_args: {"jobs": []})
        ci_candidate._record_last_failure("example/dotfiles", prefix, candidate)
    record = ci_candidate._last_failure_path(prefix)
    lock = record.with_suffix(".lock")
    later = time.time() + 8 * 86400
    ci_expiry.sweep(later)
    assert record.is_file() and lock.is_file()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "repo").rename(tmp_path / "moved")
    ci_expiry.sweep(time.time())
    assert record.is_file()
    ci_expiry.sweep(later)
    assert not record.exists()
    with unused_locks.locked(lock):
        os.utime(lock, (0, 0))
        ci_expiry.sweep(later)
        assert lock.is_file()
    ci_expiry.sweep(later)
    assert not lock.exists()
