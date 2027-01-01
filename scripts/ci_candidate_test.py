import datetime
import json
import pathlib
import re
import shlex
import subprocess
import typing

import ci_candidate
import pytest
import verification_records
from agent_toolkit._plan import locations
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git
from agent_toolkit._testing.wi_entry_files import entry_path


def _candidate(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path, str]:
    origin = tmp_path / "origin.git"
    run_git(tmp_path, "init", "--bare", str(origin))
    repository = init_repository(tmp_path / "repo", commit_message="統合先")
    run_git(repository, "branch", "develop")
    (repository / "file").write_text("候補\n", encoding="utf-8")
    sha = commit_all(repository, "候補")
    run_git(repository, "remote", "add", "origin", str(origin))
    monkeypatch.chdir(repository)
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")
    monkeypatch.setattr(ci_candidate, "_runs", lambda _repository, _prefix, _sha: [])
    monkeypatch.setattr(ci_candidate, "_waiting_priority", lambda _repository, _deadline: None)
    _fake_local_check(monkeypatch)
    return repository, origin, sha


def _fake_local_check(monkeypatch: pytest.MonkeyPatch, code: int = 0) -> list[list[str]]:
    calls: list[list[str]] = []

    def check(argv: list[str]) -> int:
        calls.append(argv)
        return code

    monkeypatch.setattr(ci_candidate.pyfltr_precommit, "main", check)
    return calls


def _own_branch() -> str:
    return ci_candidate._own_branch("ci-candidate/")


def _branches(origin: pathlib.Path) -> str:
    return run_git(origin, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads").stdout.strip()


def _fake_ci(monkeypatch: pytest.MonkeyPatch, origin: pathlib.Path, results: list[int]) -> list[list[str]]:
    calls: list[list[str]] = []

    def wait(argv: list[str]) -> int:
        calls.append(argv)
        if argv[0] == "--write-baseline":
            pathlib.Path(argv[1]).write_text("{}", encoding="utf-8")
            return 0
        assert _branches(origin), "CIの待機中は一時ブランチがoriginにある"
        return results.pop(0)

    monkeypatch.setattr(ci_candidate.wait_ci, "main", wait)
    return calls


def test_success_pushes_candidate_waits_for_ci_and_removes_branch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [0])
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]
    assert f"refs/heads/{_own_branch()}" in calls[0]
    assert calls[1][calls[1].index("--poll-interval") + 1] == "60"
    assert _branches(origin) == ""


def test_candidate_that_fails_local_checks_is_not_pushed(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    checks = _fake_local_check(monkeypatch, code=2)
    calls = _fake_ci(monkeypatch, origin, [])
    # 基点が統合先に含まれない記録は、検査を省く根拠にしない。 pyfltr: allow-comment(判断の理由)
    verification_records.record_review_static_success(repository, sha, sha)
    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    assert checks == [["--review-static", git_output(repository, "rev-parse", "develop"), "--whole"]]
    assert calls == [] and _branches(origin) == ""


def test_candidate_with_a_local_success_record_is_pushed_without_checking_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    checks = _fake_local_check(monkeypatch, code=1)
    calls = _fake_ci(monkeypatch, origin, [0])
    verification_records.record_review_static_success(repository, sha, git_output(repository, "rev-parse", "develop"))
    assert ci_candidate.main([]) == 0
    assert checks == [] and [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_queue_candidate_is_pushed_without_the_local_check(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, origin, _ = _candidate(tmp_path, monkeypatch)
    checks = _fake_local_check(monkeypatch, code=1)
    calls = _fake_ci(monkeypatch, origin, [0])
    assert ci_candidate.verify(None, prefix="ci-candidate/", timeout=1.0, local_check=False) == 0
    assert checks == [] and [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def _sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(ci_candidate.time, "monotonic", lambda: sum(slept))
    monkeypatch.setattr(ci_candidate.time, "sleep", slept.append)
    return slept


def test_lane_candidate_starts_after_the_waiting_priority_runs(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, origin, _ = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [0])
    slept = _sleeps(monkeypatch)
    answers = iter(["開始待ち", "開始待ち", None])
    monkeypatch.setattr(ci_candidate, "_waiting_priority", lambda _repository, _deadline: next(answers))
    assert ci_candidate.verify(None, prefix="ci-candidate/", timeout=1800.0) == 0
    assert len(slept) == 2 and min(slept) >= 180
    # 待った分は、CIを待つ時間から引く。 pyfltr: allow-comment(判断の理由)
    assert calls[-1][calls[-1].index("--timeout") + 1] == str(1800.0 - sum(slept))


def test_lane_candidate_starts_eventually_while_priority_runs_continue(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, origin, _ = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [0])
    elapsed = _sleeps(monkeypatch)

    def waiting(_repository: str, _deadline: float) -> str:
        elapsed.append(5.0)
        return "開始待ち"

    monkeypatch.setattr(ci_candidate, "_waiting_priority", waiting)
    assert ci_candidate.main([]) == 0
    assert sum(elapsed) == 1200
    assert float(calls[-1][calls[-1].index("--timeout") + 1]) == 600


@pytest.mark.parametrize("query_seconds", [5.0, 60.0])
def test_priority_wait_exhausts_the_timeout_before_push(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, query_seconds: float
) -> None:
    _, origin, _ = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [0])
    elapsed = _sleeps(monkeypatch)

    def waiting(_repository: str, _deadline: float) -> str:
        elapsed.append(query_seconds)
        return "開始待ち"

    monkeypatch.setattr(ci_candidate, "_waiting_priority", waiting)
    assert ci_candidate.main(["--timeout", "60"]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    assert sum(elapsed) == 60
    assert not calls and not _branches(origin)


def test_queue_candidate_does_not_wait_for_priority_runs(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    run_git(repository, "checkout", "--detach", "develop")
    run_git(repository, "merge", "--no-ff", "--no-edit", sha)
    _fake_ci(monkeypatch, origin, [0])
    slept = _sleeps(monkeypatch)
    monkeypatch.setattr(ci_candidate, "_waiting_priority", lambda _repository, _deadline: "開始待ち")
    assert ci_candidate.main([]) == 0
    assert slept == []


_FIRST = "common-ci-owner"
_LATER = "common-checks / test-linux"
_LINT = "common-checks / python-lint / python-lint-other (3.15)"


@pytest.mark.parametrize(
    ("branch", "title", "status", "ended_ago", "jobs", "ready", "waits"),
    [
        ("ci-candidate/a", "queue", "in_progress", 0, [(_FIRST, "completed"), (_LATER, "queued")], True, True),
        ("ci-candidate/a", "queue", "queued", 0, [], True, True),
        ("ci-candidate/a", "queue", "in_progress", 0, [(_FIRST, "in_progress")], True, True),
        ("ci-candidate/a", "queue", "in_progress", 0, [(_FIRST, "completed")], True, True),
        ("ci-candidate/a", "queue", "in_progress", 0, [(_FIRST, "completed"), (_LATER, "in_progress")], True, True),
        ("ci-candidate/a", "queue", "in_progress", 0, [(_LATER, "in_progress"), (_LINT, "in_progress")], True, False),
        ("release/2026-12-27-02", "便を採番する", "in_progress", 0, [(_LATER, "queued")], False, True),
        ("ci-candidate/b", "別のレーン", "queued", 0, [(_LATER, "queued")], True, False),
        ("develop", "queue", "queued", 0, [(_LATER, "queued")], True, False),
        ("ci-candidate/a", "queue", "completed", 60, [], True, True),
        ("ci-candidate/a", "queue", "completed", 60, [], False, False),
        ("ci-candidate/a", "queue", "completed", 3600, [], True, False),
    ],
)
def test_only_unstarted_or_imminent_priority_runs_are_waited_for(
    monkeypatch: pytest.MonkeyPatch,
    branch: str,
    title: str,
    status: str,
    ended_ago: int,
    jobs: list[tuple[str, str]],
    ready: bool,
    waits: bool,
) -> None:
    updated = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=ended_ago)
    run = {
        "databaseId": 1,
        "status": status,
        "url": "https://example.com/1",
        "headBranch": branch,
        "displayTitle": f"Merge commit '{'a' * 40}' into HEAD" if title == "queue" else title,
        "updatedAt": updated.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    def answer(*argv: str, deadline: float | None = None) -> str:
        if argv[:2] == ("git", "ls-remote"):
            return f"{'b' * 40}\trefs/heads/handoff/x"
        return json.dumps(
            [run] if argv[:3] == ("gh", "run", "list") else {"jobs": [{"name": name, "status": job} for name, job in jobs]}
        )

    monkeypatch.setattr(ci_candidate, "_run", answer)
    config = {"edit": "allow", "branches": ["develop", "master"], "default_branch": "develop"}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({"github.com/example/dotfiles": config}))
    state = "inbox" if ready else "adopted"
    entry_path(locations.private_notes_root(), "20261227-000000-001.md").write_text(
        f"---\ntarget_repo: github.com/example/dotfiles\ntarget_branch: develop\ntype: awi\nstate: {state}\n"
        "merge_branch: handoff/x\n---\n\n# 候補\n",
        encoding="utf-8",
    )
    assert (ci_candidate._waiting_priority("example/dotfiles", 1200) is not None) is waits


def test_new_candidate_replaces_the_previous_one_of_the_same_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, origin, first = _candidate(tmp_path, monkeypatch)
    seen: list[str] = []

    def wait(argv: list[str]) -> int:
        if argv[0] != "--write-baseline":
            seen.append(_branches(origin))
            return ci_candidate.wait_ci.EXIT_TIMEOUT if len(seen) == 1 else 0
        return 0

    monkeypatch.setattr(ci_candidate.wait_ci, "main", wait)
    assert ci_candidate.main([first]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    (repository / "file").write_text("修正\n", encoding="utf-8")
    run_git(repository, "commit", "--all", "--amend", "--message", "修正した候補")
    second = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    assert ci_candidate.main([]) == 0
    assert seen == [f"refs/heads/{_own_branch()} {sha}" for sha in (first, second)]
    assert _branches(origin) == ""


def test_waiter_of_a_replaced_candidate_is_told_to_rerun(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    (repository / "file").write_text("新しい候補\n", encoding="utf-8")
    newer = commit_all(repository, "新しい候補")
    run_git(repository, "checkout", "--quiet", sha)

    def wait(argv: list[str]) -> int:
        if argv[0] == "--write-baseline":
            return 0
        run_git(repository, "push", "--force", "origin", f"{newer}:refs/heads/{_own_branch()}")
        print("次の操作: `--follow-cancelled`を付けて再実行する")
        return ci_candidate.wait_ci.EXIT_CI_FAILED

    monkeypatch.setattr(ci_candidate.wait_ci, "main", wait)
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    assert _branches(origin) == f"refs/heads/{_own_branch()} {newer}"
    output = capsys.readouterr().out
    last = output.splitlines()[-1]
    assert newer in last and "置き換わった" in last and "次の操作: 同じ引数で再実行し" in last
    assert "成功しなかった" not in output


@pytest.mark.parametrize(
    "code", [0, ci_candidate.wait_ci.EXIT_CI_FAILED, ci_candidate.wait_ci.EXIT_TIMEOUT, ci_candidate.wait_ci.EXIT_GH_ERROR]
)
def test_same_commit_running_for_another_worktree_is_shared(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_TIMEOUT])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    branches = _branches(origin)
    worktree = tmp_path / "other"
    run_git(repository, "worktree", "add", "--detach", str(worktree), sha)
    first = _own_branch()
    monkeypatch.chdir(worktree)
    assert _own_branch() != first
    calls = _fake_ci(monkeypatch, origin, [code])
    assert ci_candidate.main([sha]) == code
    assert [call[0] for call in calls] == ["--baseline"]
    assert _branches(origin) == branches


def test_unregistered_run_of_another_worktree_is_replaced_by_an_own_run(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_TIMEOUT])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    branches = _branches(origin)
    worktree = tmp_path / "other"
    run_git(repository, "worktree", "add", "--detach", str(worktree), sha)
    monkeypatch.chdir(worktree)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_NO_RUNS, 0])
    monkeypatch.setattr(ci_candidate, "_check_previous_failures", lambda *_: pytest.fail("前回失敗を照会した"))
    monkeypatch.setattr(ci_candidate, "_record_pending_run", lambda *_: pytest.fail("前回失敗用に記録した"))
    assert ci_candidate.verify(sha, prefix="ci-candidate/", timeout=60, check_previous_failures=False) == 0
    assert [call[0] for call in calls] == ["--baseline", "--write-baseline", "--baseline"]
    assert f"refs/heads/{_own_branch()}" in calls[1]
    assert _branches(origin) == branches


class _FakeRun:
    """落ちたジョブの再実行を頼まれると、次の試行として`later`の結果で終わるrun。 pyfltr: allow-comment(判断の理由)"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, first: str, later: str, *, refuses: bool = False) -> None:
        self.row: dict[str, typing.Any] = {
            "databaseId": 7,
            "attempt": 1,
            "status": "completed",
            "conclusion": first,
            "url": "https://example.org/7",
        }
        self.later, self.refuses, self.reruns = later, refuses, 0
        self.finish_after = 0
        run = ci_candidate._run

        def fake(*argv: str, **kwargs: typing.Any) -> str:
            if argv[:3] == ("gh", "run", "rerun"):
                assert argv[3:5] == ("7", "--failed")
                if self.refuses:
                    raise subprocess.CalledProcessError(1, argv, stderr="cannot be rerun")
                self.reruns += 1
                self.row |= {"attempt": self.row["attempt"] + 1, "status": "in_progress", "conclusion": ""}
                return ""
            if argv[:3] == ("gh", "run", "view"):
                if self.row["status"] != "completed" and self.finish_after <= 0:
                    self.row |= {"status": "completed", "conclusion": self.later}
                self.finish_after -= 1
                job = {
                    "databaseId": 100 + self.row["attempt"],
                    "name": "browser-e2e (2/3)",
                    "conclusion": self.row["conclusion"],
                }
                return json.dumps({**self.row, "jobs": [job]})
            return run(*argv, **kwargs)

        monkeypatch.setattr(ci_candidate, "_run", fake)
        monkeypatch.setattr(ci_candidate, "_runs", lambda *_args: [{**self.row, "headBranch": "ci-candidate/x"}])
        monkeypatch.setattr(ci_candidate.time, "sleep", lambda _seconds: None)
        monkeypatch.setattr(ci_candidate.ci_failure_details.wait_ci_failed_tests, "fetch_with_gh", self._log)

    def _log(self, command: typing.Sequence[str], _timeout: float) -> bytes:
        if "/annotations" in command[2]:
            raise OSError("HTTP 404")
        job_id = next(part for part in command if "/jobs/" in part).split("/jobs/")[1].split("/")[0]
        return f"FAILED tests/browser_test.py::test_job_{job_id} - assert False\n".encode()


@pytest.mark.parametrize(("later", "code"), [("success", 0), ("failure", ci_candidate.wait_ci.EXIT_CI_FAILED)])
def test_failed_run_of_the_same_commit_reruns_only_its_failed_jobs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], later: str, code: int
) -> None:
    _, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [])
    run = _FakeRun(monkeypatch, "failure", later)
    assert ci_candidate.main([sha]) == code
    assert run.reruns == 1 and calls == [] and _branches(origin) == ""
    out = capsys.readouterr().out
    log = ci_candidate._baseline("ci-candidate/", sha).with_suffix(".json.logs") / "job-102.log"
    shown = ("browser-e2e (2/3)", "tests/browser_test.py::test_job_102", str(log))
    assert [text in out for text in shown] == [bool(code)] * 3
    assert "test_job_101" not in out and log.is_file() is bool(code)


def test_failure_shown_after_the_rerun_does_not_stop_the_next_candidate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, origin, first_sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [0])
    run = _FakeRun(monkeypatch, "failure", "failure")
    assert ci_candidate.main([first_sha]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    record = json.loads(ci_candidate._last_failure_path().read_text(encoding="utf-8"))
    assert (record["candidate"], record["shown_job_ids"]) == (first_sha, [102])
    monkeypatch.setattr(ci_candidate, "_runs", lambda *_args: [])
    (repository / "file").write_text("修正済み\n", encoding="utf-8")
    commit_all(repository, "修正済み")
    assert ci_candidate.main([]) == 0
    assert run.reruns == 1 and [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_rerun_that_outlasts_the_wait_is_followed_without_another_rerun(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, origin, _ = _candidate(tmp_path, monkeypatch)
    _fake_ci(monkeypatch, origin, [])
    run = _FakeRun(monkeypatch, "failure", "failure")
    run.finish_after = 2
    assert ci_candidate.main(["--timeout", "0"]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    assert run.reruns == 1
    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    assert run.reruns == 1, "続きの待機は、やり直しを増やさない"
    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    assert run.reruns == 2, "結果を返した後の起動は、新しいやり直しである"


@pytest.mark.parametrize("recovers", [True, False])
def test_rate_limit_while_waiting_for_the_rerun_is_waited_out_until_the_deadline(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, recovers: bool
) -> None:
    _, origin, _ = _candidate(tmp_path, monkeypatch)
    _fake_ci(monkeypatch, origin, [])
    run = _FakeRun(monkeypatch, "failure", "success")
    fake, now, refused = ci_candidate._run, [0.0], [0]

    def limited(*argv: str, **kwargs: typing.Any) -> str:
        if argv[:3] == ("gh", "run", "view") and run.reruns and (not recovers or refused[0] < 5):
            refused[0] += 1
            raise subprocess.CalledProcessError(1, argv, stderr="HTTP 403: API rate limit exceeded for user ID 1.")
        return fake(*argv, **kwargs)

    monkeypatch.setattr(ci_candidate, "_run", limited)
    monkeypatch.setattr(ci_candidate.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ci_candidate.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    assert ci_candidate.main([]) == (0 if recovers else 3)
    assert refused[0] >= 5
    if not recovers:
        error = capsys.readouterr().err
        assert "利用制限" in error and "ghの認証を確かめて" not in error


@pytest.mark.parametrize("case", ["cancelled", "refused"])
def test_run_that_cannot_be_rerun_starts_the_whole_ci(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _, origin, _ = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [0])
    run = _FakeRun(monkeypatch, "failure", "cancelled", refuses=case == "refused")
    run.finish_after = 2
    elapsed = _sleeps(monkeypatch)
    assert ci_candidate.main([]) == 0
    if case == "cancelled":
        assert sum(elapsed) > 0
        assert float(calls[-1][calls[-1].index("--timeout") + 1]) == 1800 - sum(elapsed)
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_branch_name_does_not_expose_the_host_or_the_path(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _candidate(tmp_path, monkeypatch)
    assert re.fullmatch(r"ci-candidate/[0-9a-f]{12}", _own_branch())


@pytest.mark.parametrize(
    ("branch", "conclusion", "reused"),
    [
        ("ci-candidate/other", "success", True),
        ("ci-candidate/other", "failure", False),
        ("fix/topic", "success", False),
        ("ci-lane/other", "success", False),
    ],
)
def test_only_successful_candidate_runs_are_reused(
    monkeypatch: pytest.MonkeyPatch, branch: str, conclusion: str, *, reused: bool
) -> None:
    url = "https://example.org/runs/1"
    runs = [{"status": "completed", "conclusion": conclusion, "url": url, "headBranch": branch}]
    monkeypatch.setattr(ci_candidate, "_run", lambda *_argv: json.dumps(runs))
    assert ci_candidate._succeeded("example/dotfiles", "ci-candidate/", "a" * 40) == (url if reused else None)


@pytest.mark.parametrize(
    ("path", "text", "needed"),
    [
        ("agent-toolkit/agent_toolkit/_atk/lane.py", "", False),
        ("docs/development/note.md", "", False),
        ("some_test.py", "import pytest\n", False),
        ("some_test.py", "@pytest.mark.linux_vm\n", True),
        ("some_test.py", "@pytest.mark.parametrize('kind', installer_runners())\n", True),
        ("some_test.py", "@pytest.mark.windows\n", False),
        ("some_test.py", '@pytest.mark.windows\n@pytest.mark.skipif(os.name != "nt", reason="")\n', True),
        ("agent-toolkit/agent_toolkit/_agents_server/codex_rpc_test.py", "", True),
        ("libexec/update_script_run.py", "", True),
        ("pytools/post_apply.py", "", True),
        ("rust/atk-launcher/src/main.rs", "", True),
        ("uv.lock", "", True),
        ("install.sh", "", True),
        ("pytools/_internal/post_apply.py", "", True),
        (".chezmoi-source/dot_bashrc.tmpl", "", True),
        ("scripts/a.ps1", "", True),
        (".github/workflows/ci.yaml", "", True),
    ],
)
def test_lane_runs_every_job_for_what_only_the_skipped_jobs_check(
    tmp_path: pathlib.Path, path: str, text: str, *, needed: bool
) -> None:
    (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / path).write_text(text, encoding="utf-8")
    assert bool(ci_candidate.platform_reasons(tmp_path, [path])) is needed


@pytest.mark.parametrize("change", ["before", "after", "absent"])
def test_cleanup_preserves_a_replaced_candidate(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    ref = f"refs/heads/{_own_branch()}"
    _fake_ci(monkeypatch, origin, [0])
    read_head = ci_candidate._remote_head
    replacement: str | None = None

    def replace() -> None:
        nonlocal replacement
        if change == "absent":
            run_git(origin, "update-ref", "-d", ref, sha)
            replacement = ""
        else:
            (repository / "file").write_text("別の更新\n", encoding="utf-8")
            replacement = commit_all(repository, "別の更新")
            run_git(repository, "push", "origin", f"{replacement}:{ref}")

    def remote_head(branch: str) -> str:
        if _branches(origin) != f"{ref} {sha}":
            return read_head(branch)
        if change != "after":
            replace()
        observed = read_head(branch)
        if change == "after":
            replace()
        return observed

    monkeypatch.setattr(ci_candidate, "_remote_head", remote_head)
    assert ci_candidate.main([sha]) == 0
    assert replacement is not None
    assert _branches(origin) == (f"{ref} {replacement}" if replacement else "")


@pytest.mark.parametrize("code", [0, ci_candidate.wait_ci.EXIT_CI_FAILED])
def test_failed_deletion_of_the_candidate_keeps_the_ci_result(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    hook = repository / ".git/hooks/pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        "#!/bin/sh\nwhile read -r _ oid _; do case $oid in *[!0]*) ;; *) printf 'broken-tree\\377' >&2; exit 1;; esac; done\n"
    )
    hook.chmod(0o755)
    _fake_ci(monkeypatch, origin, [code])
    assert ci_candidate.main([sha]) == code
    assert _branches(origin) == f"refs/heads/{_own_branch()} {sha}"
    assert verification_records.has_impact_success(repository, sha) is (code == 0)
    captured = capsys.readouterr()
    assert f"一時ブランチ {_own_branch()} を消せずに残した" in captured.out and "broken-tree" in captured.out
    assert "確かめられない" not in captured.err and "認証" not in captured.err
    hook.unlink()
    command = re.search(r"`git (push [^`]+)`", captured.out)
    assert command
    arguments = shlex.split(command[1])
    ref = f"refs/heads/{_own_branch()}"
    run_git(repository, "push", "--force", "origin", f"develop:{ref}")
    assert run_git(repository, *arguments, check=False).returncode != 0
    assert _branches(origin) == f"{ref} {git_output(repository, 'rev-parse', 'develop')}"
    run_git(repository, "push", "origin", f"{sha}:{ref}")
    run_git(repository, *arguments)
    assert _branches(origin) == ""


def test_timeout_keeps_the_run_and_rerun_resumes_waiting_without_pushing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_TIMEOUT, 0])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    assert _branches(origin) == f"refs/heads/{_own_branch()} {sha}"
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline", "--baseline"]
    assert _branches(origin) == ""


def test_failed_query_keeps_the_run_and_rerun_resumes_waiting_without_pushing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_GH_ERROR, 0])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_GH_ERROR
    assert _branches(origin) == f"refs/heads/{_own_branch()} {sha}"
    output = capsys.readouterr().out
    assert "照会できなかった" in output and "同じ引数で再実行すると、同じrunの待機を再開する" in output
    assert "失敗を直したコミット" not in output
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline", "--baseline"]
    assert _branches(origin) == ""


def test_unregistered_run_is_started_again_by_the_same_command(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_NO_RUNS, 0])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_NO_RUNS
    assert _branches(origin) == ""
    output = capsys.readouterr().out
    assert "登録されなかった" in output and "同じ引数で再実行し" in output
    assert "失敗を直したコミット" not in output
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline", "--write-baseline", "--baseline"]


def test_failure_removes_branch_so_a_rerun_starts_a_new_run(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_CI_FAILED, 0])
    assert ci_candidate.main([sha]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    assert _branches(origin) == ""
    assert ci_candidate.main([sha]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline", "--write-baseline", "--baseline"]


def test_early_failure_points_to_existing_run_only_for_candidate(tmp_path, monkeypatch, capsys):
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    records = ci_candidate.wait_ci_records

    def wait(argv):
        if argv[0] == "--write-baseline":
            pathlib.Path(argv[1]).write_text("{}", encoding="utf-8")
            return 0
        job = records.JobRecord(
            databaseId=11, runId=7, status="completed", conclusion="failure", name="test", allowFailure=False, url=""
        )
        return records.report_new_failures(
            [{"databaseId": 7, "status": "in_progress"}], [job], "github", "example/dotfiles", set(), lambda _: None
        )

    monkeypatch.setattr(ci_candidate.wait_ci, "main", wait)
    assert ci_candidate.main([sha]) == records.EXIT_NEW_FAILURE
    assert _branches(origin) == ""
    error = capsys.readouterr().err
    assert f"gh run list --commit {sha}" in error and "gh run view" in error
    assert "同じ引数" not in error
    assert wait(["--baseline"]) == records.EXIT_NEW_FAILURE
    assert "同じ引数" in capsys.readouterr().err


def test_commit_that_already_passed_ci_is_not_run_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [])
    monkeypatch.setattr(ci_candidate, "_succeeded", lambda _repository, _prefix, _sha: "https://example.org/runs/1")
    assert ci_candidate.main([sha]) == 0
    assert calls == []
    assert _branches(origin) == ""


def test_candidate_must_contain_the_integration_target(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, origin, _sha = _candidate(tmp_path, monkeypatch)
    tree = run_git(repository, "write-tree").stdout.strip()
    unrelated = run_git(repository, "commit-tree", tree, "-m", "別ブランチ").stdout.strip()
    calls = _fake_ci(monkeypatch, origin, [])
    assert ci_candidate.main([unrelated]) == ci_candidate.wait_ci.EXIT_USAGE
    assert calls == []


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ([f"src/m{index}.py" for index in range(200)], "200件以上"),
        (".github/workflows/ci.yaml", "CIの設定"),
        ("scripts/ci_owner.py", "CIの設定"),
        ("agent-toolkit/agent_toolkit/_testing/work_scenarios.py", "性能回帰のチェック"),
        ("agent-toolkit/agent_toolkit/perf_regression_test.py", "性能回帰のチェック"),
        ("bin/atk.cmd", "Windows"),
        ("share/setup.ps1", "Windows"),
        (".chezmoi-source/run_setup-windows.ps1.tmpl", "Windows"),
        ("share/claude_settings_json_managed.win32.json", "Windows"),
        (".github/actions/ci-test-windows/action.yml", "Windows"),
        ("agent-toolkit/agent_toolkit/_agents_server/windows_service_transport.py", "Windows"),
        ("agent-toolkit/agent_toolkit/_agents_server/windows_service_transport_test.py", "Windows"),
        ("libexec/update_stopped_windows_test.py", "Windows"),
        ("pytools/Windows_Setup.py", "Windows"),
        ("libexec/update_dotfiles.py", "更新の処理"),
        ("libexec/_update_dotfiles_pty_runner.py", "更新の処理"),
        ("bin/update-dotfiles", "更新の処理"),
        ("scripts/check_update_dotfiles_upgrade.py", "更新の処理"),
        (".chezmoi-source/run_after_post-apply.sh.tmpl", "更新の処理"),
        (".chezmoi-source/.chezmoi.toml.tmpl", "更新の処理"),
        (".chezmoiroot", "更新の処理"),
    ],
)
def test_required_reasons_match_each_condition(paths: list[str] | str, expected: str) -> None:
    reasons = ci_candidate.required_reasons([paths] if isinstance(paths, str) else paths)
    assert any(expected in reason for reason in reasons), reasons


@pytest.mark.parametrize(
    "paths",
    [
        [f"src/m{index}.md" for index in range(199)],
        ["scripts/ci_notes.md", "docs/github.md"],
        ["share/settings.posix.json", "bin/atk"],
        [".chezmoi-source/dot_agents/rules/run_notes.md", ".chezmoi-source/dot_config/update.toml"],
    ],
)
def test_required_reasons_are_empty_outside_the_conditions(paths: list[str]) -> None:
    assert ci_candidate.required_reasons(paths) == []


@pytest.mark.parametrize(
    "paths",
    [
        ["scripts/pyfltr_precommit.py", "agent-toolkit/agent_toolkit/_testing/scenarios.py"],
        ["pytools/media_remote/_window_api.py", "agent-toolkit/agent_toolkit/session_review_window_test.py"],
        [f"src/m{index}.py" for index in range(200)],
    ],
)
def test_locally_checkable_python_needs_ci_only_for_integration(paths: list[str]) -> None:
    assert ci_candidate.ci_only_reasons(paths) == []
    assert any("Python" in reason for reason in ci_candidate.required_reasons(paths))


def test_required_only_skips_push_when_no_condition_matches(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, origin, base = _candidate(tmp_path, monkeypatch)
    (repository / "file").write_text("変更\n", encoding="utf-8")
    commit_all(repository, "小さな変更")
    calls = _fake_ci(monkeypatch, origin, [0])
    assert ci_candidate.main([base, "--required-only"]) == 0
    assert calls == [] and _branches(origin) == ""


@pytest.mark.parametrize("name", ["setup.ps1", "設定.ps1", ".github/設定.yaml"])
def test_required_only_waits_for_ci_when_a_condition_matches(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    repository, origin, base = _candidate(tmp_path, monkeypatch)
    run_git(repository, "config", "core.quotePath", "true")
    (repository / name).parent.mkdir(exist_ok=True)
    (repository / name).write_text("変更\n", encoding="utf-8")
    commit_all(repository, "Windowsの経路")
    calls = _fake_ci(monkeypatch, origin, [0])
    assert ci_candidate.main([base, "--required-only"]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_candidate_must_contain_the_released_branch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, origin, sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [0])
    (repository / "file").write_text("公開した修正\n", encoding="utf-8")
    released = commit_all(repository, "公開した修正")
    run_git(repository, "push", "origin", f"{released}:refs/heads/master")
    run_git(repository, "checkout", "--quiet", sha)
    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    assert not calls and _branches(origin) == f"refs/heads/master {released}"
    assert released in (output := capsys.readouterr().out) and "git merge origin/master" in output
    run_git(repository, "merge", "--quiet", released)
    assert ci_candidate.main([]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_required_only_needs_the_integration_target(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _candidate(tmp_path, monkeypatch)
    assert ci_candidate.main(["--required-only"]) == ci_candidate.wait_ci.EXIT_USAGE


def _mock_first_failed_run(monkeypatch: pytest.MonkeyPatch, first_sha: str, run_id: int, calls: list[list[str]]) -> None:
    monkeypatch.setattr(
        ci_candidate,
        "_runs",
        lambda _repo, _prefix, sha: (
            [
                {
                    "databaseId": run_id,
                    "attempt": 1,
                    "status": "completed",
                    "conclusion": "failure",
                    "url": f"https://example/runs/{run_id}",
                }
            ]
            if sha == first_sha and calls
            else []
        ),
    )


def test_resubmit_reports_later_failed_jobs_before_push_and_allows_retry_after_ack(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, origin, first_sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_CI_FAILED, 0])
    run_id = 9001
    _mock_first_failed_run(monkeypatch, first_sha, run_id, calls)
    job_states = iter(
        [
            {
                "databaseId": run_id,
                "url": f"https://example/runs/{run_id}",
                "jobs": [
                    {"databaseId": 101, "name": "interleaving", "conclusion": "failure"},
                    {"databaseId": 102, "name": "browser-e2e (1/3)", "conclusion": None, "status": "in_progress"},
                ],
            },
            {
                "databaseId": run_id,
                "url": f"https://example/runs/{run_id}",
                "jobs": [
                    {"databaseId": 101, "name": "interleaving", "conclusion": "failure"},
                    {"databaseId": 102, "name": "browser-e2e (1/3)", "conclusion": "failure"},
                    {"databaseId": 103, "name": "pytest (2/2)", "conclusion": None, "status": "in_progress"},
                ],
            },
            {
                "databaseId": run_id,
                "url": f"https://example/runs/{run_id}",
                "jobs": [
                    {"databaseId": 101, "name": "interleaving", "conclusion": "failure"},
                    {"databaseId": 102, "name": "browser-e2e (1/3)", "conclusion": "failure"},
                ],
            },
        ]
    )
    monkeypatch.setattr(ci_candidate, "_fetch_run_jobs", lambda _repo, _run_id: next(job_states))
    monkeypatch.setattr(
        ci_candidate.ci_failure_details.wait_ci_failed_tests,
        "fetch_with_gh",
        lambda _cmd, _timeout: b"FAILED tests/browser_shared_operations_test.py::test_example - assert False\n",
    )

    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    assert ci_candidate._last_failure_path().is_file()

    (repository / "file").write_text("1つ目だけ修正\n", encoding="utf-8")
    commit_all(repository, "1つ目だけ修正")
    calls.clear()
    capsys.readouterr()

    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    out = capsys.readouterr().out
    assert "browser-e2e (1/3)" in out
    assert "tests/browser_shared_operations_test.py::test_example" in out
    assert calls == [] and _branches(origin) == ""

    (repository / "file").write_text("2つ目も修正\n", encoding="utf-8")
    commit_all(repository, "2つ目も修正")
    assert ci_candidate.main([]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]
    assert not ci_candidate._last_failure_path().is_file()


def test_resubmit_proceeds_immediately_when_only_first_job_failed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, origin, first_sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_CI_FAILED, 0])
    run_id = 9002
    _mock_first_failed_run(monkeypatch, first_sha, run_id, calls)
    run_data = {
        "databaseId": run_id,
        "url": f"https://example/runs/{run_id}",
        "jobs": [
            {"databaseId": 201, "name": "pytest (1/2)", "conclusion": "failure"},
            {"databaseId": 202, "name": "pytest (2/2)", "conclusion": "success"},
        ],
    }
    monkeypatch.setattr(ci_candidate, "_fetch_run_jobs", lambda _repo, _run_id: run_data)
    log = ci_candidate._logs_dir(ci_candidate._PREFIX, first_sha) / "job-201.log"
    log.parent.mkdir(parents=True)
    log.write_text("FAILED tests/a_test.py::test_a", encoding="utf-8")

    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    (repository / "file").write_text("修正済み\n", encoding="utf-8")
    commit_all(repository, "修正済み")
    calls.clear()
    assert ci_candidate.main([]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_merge_queue_mode_skips_previous_failure_check(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, origin, first_sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [0])
    path = ci_candidate._last_failure_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"candidate": "0" * 40, "run_id": 9999, "shown_job_ids": []}), encoding="utf-8")
    monkeypatch.setattr(
        ci_candidate,
        "_fetch_run_jobs",
        lambda _repo, _run_id: (_ for _ in ()).throw(AssertionError("should not be called")),
    )
    assert (
        ci_candidate.verify(None, prefix="ci-candidate/", timeout=10.0, local_check=False, check_previous_failures=False) == 0
    )
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_new_lane_branch_ignores_previous_lane_failure_record(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, origin, first_sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_CI_FAILED, 0])
    run_id = 9003
    _mock_first_failed_run(monkeypatch, first_sha, run_id, calls)
    job_states = iter(
        [
            {
                "databaseId": run_id,
                "url": f"https://example/runs/{run_id}",
                "jobs": [
                    {"databaseId": 301, "name": "interleaving", "conclusion": "failure"},
                    {"databaseId": 302, "name": "browser-e2e (1/3)", "conclusion": None, "status": "in_progress"},
                ],
            },
            {
                "databaseId": run_id,
                "url": f"https://example/runs/{run_id}",
                "jobs": [
                    {"databaseId": 301, "name": "interleaving", "conclusion": "failure"},
                    {"databaseId": 302, "name": "browser-e2e (1/3)", "conclusion": "failure"},
                ],
            },
        ]
    )
    monkeypatch.setattr(ci_candidate, "_fetch_run_jobs", lambda _repo, _run_id: next(job_states))

    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    assert ci_candidate._last_failure_path().is_file()

    run_git(repository, "checkout", "-b", "process-wi-develop-lane-new")
    (repository / "file").write_text("別レーンの変更\n", encoding="utf-8")
    commit_all(repository, "別レーンの変更")
    calls.clear()
    assert ci_candidate.main([]) == 0
    assert [call[0] for call in calls] == ["--write-baseline", "--baseline"]


def test_resubmit_after_timeout_reports_later_failed_jobs_and_proceeds_if_none(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, origin, first_sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_TIMEOUT, 0])
    run_id = 9004
    _mock_first_failed_run(monkeypatch, first_sha, run_id, calls)
    job_states = iter(
        [
            {
                "databaseId": run_id,
                "url": f"https://example/runs/{run_id}",
                "jobs": [{"databaseId": 401, "name": "pytest (2/2)", "conclusion": "failure"}],
            },
            {
                "databaseId": run_id,
                "url": f"https://example/runs/{run_id}",
                "jobs": [{"databaseId": 401, "name": "pytest (2/2)", "conclusion": "failure"}],
            },
        ]
    )
    monkeypatch.setattr(ci_candidate, "_fetch_run_jobs", lambda _repo, _run_id: next(job_states))
    monkeypatch.setattr(
        ci_candidate.ci_failure_details.wait_ci_failed_tests,
        "fetch_with_gh",
        lambda _cmd, _timeout: b"FAILED tests/timeout_follow_up_test.py::test_late - assert False\n",
    )

    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    assert ci_candidate._last_failure_path().is_file()

    (repository / "file").write_text("時間切れ後の別コミット\n", encoding="utf-8")
    commit_all(repository, "時間切れ後の別コミット")
    capsys.readouterr()
    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_CI_FAILED
    out = capsys.readouterr().out
    assert "pytest (2/2)" in out
    assert "tests/timeout_follow_up_test.py::test_late" in out

    assert ci_candidate.main([]) == 0
    assert not ci_candidate._last_failure_path().is_file()


def test_resubmit_after_timeout_with_no_failed_jobs_proceeds_immediately(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, origin, first_sha = _candidate(tmp_path, monkeypatch)
    calls = _fake_ci(monkeypatch, origin, [ci_candidate.wait_ci.EXIT_TIMEOUT, 0])
    run_id = 9005
    _mock_first_failed_run(monkeypatch, first_sha, run_id, calls)
    monkeypatch.setattr(
        ci_candidate,
        "_fetch_run_jobs",
        lambda _repo, _run_id: {
            "databaseId": run_id,
            "url": f"https://example/runs/{run_id}",
            "jobs": [{"databaseId": 501, "name": "pytest (1/2)", "conclusion": "success"}],
        },
    )

    assert ci_candidate.main([]) == ci_candidate.wait_ci.EXIT_TIMEOUT
    (repository / "file").write_text("失敗なし後の別コミット\n", encoding="utf-8")
    commit_all(repository, "失敗なし後の別コミット")
    assert ci_candidate.main([]) == 0
