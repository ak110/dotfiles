import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from agent_toolkit._atk import commit_ci, wait_ci_forge
from agent_toolkit._atk.wait_ci_records import RunDiscovery, RunListError
from agent_toolkit._common import process_tree
from agent_toolkit._git import stale_lock

from pytools import releaser
from pytools._internal.releaser_test_support import make_commit, setup_git_repo
from pytools.releaser import (
    _check_ci_success,
    _dispatch_release_workflow,
    _ensure_clean_working_tree,
    _ReleaserError,
    _ReleaseTarget,
    _run_gh_json_read,
    _run_release_flow,
    _sync_local_repo,
    _wait_for_ci,
    _watch_run,
)

_REPO = "github.com/octo/project"
_SHA = "a" * 40
_READ = ["gh", "run", "list"]
_LIMITED = "failed to get run: HTTP 403: API rate limit exceeded for user ID 1."
_TARGET = _ReleaseTarget("github.com", "octo/project", "master", _SHA)


@pytest.fixture
def _mock_gh_read_entry(monkeypatch):
    monkeypatch.setattr(releaser, "run_with_timeout", lambda *args, **kwargs: subprocess.run(*args, **kwargs))


@pytest.mark.usefixtures("_mock_gh_read_entry")
class TestGhReadPolicy:
    @pytest.mark.parametrize("output", ["", "invalid", None])
    def test_workflow_name_falls_back_on_read_error(self, output: str | None) -> None:
        with patch.object(releaser, "run_with_timeout") as run:
            if output is None:
                run.side_effect = subprocess.TimeoutExpired("gh", 10)
            else:
                run.return_value = subprocess.CompletedProcess(["gh"], 0, output, "")
            assert releaser._get_release_workflow_name(_TARGET) == "release.yaml"
            assert run.call_args.kwargs["timeout"] > 0

    @pytest.mark.parametrize(
        "stderr",
        [
            "HTTP 500",
            "gh: HTTP 520",
            "HTTP 529",
            "Connection timed out",
            "Connection reset by peer",
            "connection refused",
            "Could not resolve host",
            "unexpected disconnect",
            "early EOF",
            'Get "https://api.github.com/repos/example/project/releases": EOF',
            "TLS handshake timeout",
        ],
    )
    def test_transient_commit_list_failure_recovers(self, stderr: str) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1, stderr=stderr),
            _completed_process(stdout='[{"databaseId": 2}]'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results) as run,
            patch("time.sleep", sleeps.append),
            patch("random.uniform", _upper_bound),
        ):
            runs = _run_gh_json_read(
                _READ,
                attempts=2,
                timeout=7,
            )
        assert runs == [{"databaseId": 2}]
        assert sleeps == [1.5]
        assert run.call_count == 2
        assert run.call_args_list[0].kwargs["timeout"] == 7

    def test_timeout_for_commit_list_recovers(self) -> None:
        sleeps: list[float] = []
        results = [
            subprocess.TimeoutExpired(["gh", "run", "list"], 4, stderr=b"HTTP 502"),
            _completed_process(stdout='[{"databaseId": 3}]'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            patch("time.sleep", sleeps.append),
            patch("random.uniform", _upper_bound),
        ):
            runs = _run_gh_json_read(
                _READ,
                attempts=2,
                timeout=4,
            )
        assert runs == [{"databaseId": 3}]
        assert sleeps == [1.5]

    @pytest.mark.parametrize("stderr", ["HTTP 404: Not Found", "HTTP 403: EOF", "Authentication failed: EOF"])
    def test_permanent_failure_is_not_retried(self, stderr: str) -> None:
        with (
            patch(
                "pytools.releaser.subprocess.run",
                return_value=_completed_process(returncode=1, stderr=stderr),
            ) as run,
            pytest.raises(_ReleaserError, match=stderr),
        ):
            _run_gh_json_read(_READ, attempts=3)
        assert run.call_count == 1

    def test_retry_exhaustion_preserves_last_stderr(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1, stderr="HTTP 500: first"),
            _completed_process(returncode=1, stderr="HTTP 502: second"),
            _completed_process(returncode=1, stderr="HTTP 503: last"),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match="HTTP 503: last"),
            patch("time.sleep", sleeps.append),
            patch("random.uniform", _upper_bound),
        ):
            _run_gh_json_read(_READ)
        assert sleeps == [1.5, 3.0]

    def test_invalid_json_is_not_retried_and_preserves_stderr(self) -> None:
        with (
            patch(
                "pytools.releaser.subprocess.run",
                return_value=_completed_process(stdout="not-json", stderr="response parse context"),
            ) as run,
            pytest.raises(_ReleaserError, match="response parse context"),
        ):
            _run_gh_json_read(_READ, attempts=3)
        assert run.call_count == 1


class TestCheckRunsSuccess:
    def test_failure_guides_job_logs_with_escape_sequences(self) -> None:
        expected_command = "gh api repos/<owner>/<repo>/actions/jobs/<job ID>/logs --allow-escape-sequences"
        with pytest.raises(_ReleaserError) as exc_info:
            _check_ci_success(commit_ci.CommitCi(commit_ci.State.FAILURE, [_ci_run(1, "push", "failure")]))
        assert expected_command in str(exc_info.value)


@pytest.mark.usefixtures("_mock_gh_read_entry")
class TestWatchRun:
    def test_transient_view_failure_recovers_completed_success(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(returncode=1, stderr="HTTP 500"),
            _completed_process(stdout='{"status": "completed", "conclusion": "success"}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results) as run,
            patch("time.sleep", sleeps.append),
            patch("random.uniform", _upper_bound),
        ):
            _watch_run(
                _REPO,
                42,
                attempts=2,
                timeout=6,
                sleep=sleeps.append,
                random_uniform=_upper_bound,
            )
        assert run.call_count == 3
        assert sleeps == [1.5]
        assert run.call_args_list[1].kwargs["timeout"] == 6

    def test_view_not_found_right_after_dispatch_recovers(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(returncode=1, stderr="failed to get run: HTTP 404: Not Found"),
            _completed_process(stdout='{"status": "completed", "conclusion": "success"}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results) as run,
            patch("time.sleep", sleeps.append),
            patch("random.uniform", _upper_bound),
        ):
            _watch_run(_REPO, 42, attempts=2, sleep=sleeps.append, random_uniform=_upper_bound)
        assert run.call_count == 3
        assert sleeps == [1.5]

    @pytest.mark.parametrize("conclusion", ["failure", "skipped", "neutral"])
    @pytest.mark.parametrize("watch_status", [0, 1])
    def test_completed_failure_guides_job_logs_with_escape_sequences(self, conclusion: str, watch_status: int) -> None:
        expected_command = "gh api repos/<owner>/<repo>/actions/jobs/<job ID>/logs --allow-escape-sequences"
        results = [
            _completed_process(returncode=watch_status),
            _completed_process(stdout=f'{{"status": "completed", "conclusion": "{conclusion}"}}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match=f"conclusion={conclusion}") as exc_info,
        ):
            _watch_run(_REPO, 42)
        assert expected_command in str(exc_info.value)
        if conclusion != "failure":
            assert f"gh run view 42 --repo={_REPO} --web" in str(exc_info.value)
            assert "失敗ジョブのID" not in str(exc_info.value)

    def test_incomplete_run_restarts_watch(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "in_progress", "conclusion": null}'),
            _completed_process(),
            _completed_process(stdout='{"status": "completed", "conclusion": "success"}'),
        ]
        with patch("pytools.releaser.subprocess.run", side_effect=results) as run:
            _watch_run(_REPO, 42, sleep=sleeps.append, random_uniform=_upper_bound)
        watch_calls = [call for call in run.call_args_list if call.args[0][2] == "watch"]
        assert len(watch_calls) == 2
        assert [call.args[0] for call in watch_calls] == [
            ["gh", "run", "watch", "42", f"--repo={_REPO}", "--compact", "--interval=15", "--exit-status"],
            ["gh", "run", "watch", "42", f"--repo={_REPO}", "--compact", "--interval=15", "--exit-status"],
        ]
        assert sleeps == [1.0]

    def test_incomplete_run_exhaustion_is_api_error(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "pending", "conclusion": null}'),
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "pending", "conclusion": null}'),
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "pending", "conclusion": null}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match="状態取得が再試行上限"),
        ):
            _watch_run(_REPO, 42, sleep=sleeps.append, random_uniform=_upper_bound)
        assert sleeps == [1.0, 2.0]

    def test_unclassifiable_view_is_api_error(self) -> None:
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "unknown", "conclusion": null}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match="状態を判定できません"),
        ):
            _watch_run(_REPO, 42)

    def test_completed_view_without_conclusion_is_api_error(self) -> None:
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "completed", "conclusion": null}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match="完了結果を取得できません"),
        ):
            _watch_run(_REPO, 42)

    @pytest.mark.parametrize("actual_sha", [_SHA, "b" * 40, None])
    def test_release_watches_only_the_dispatched_run(self, tmp_path: Path, actual_sha: str | None) -> None:
        workflow_path = tmp_path / ".github" / "workflows" / "release.yaml"
        workflow_path.parent.mkdir(parents=True)
        workflow_path.write_text("name: release\n", encoding="utf-8")
        with (
            patch("pytools.releaser._get_git_root", return_value=tmp_path),
            patch("pytools.releaser._ensure_default_branch", return_value="master"),
            patch("pytools.releaser._ensure_clean_working_tree"),
            patch("pytools.releaser._get_head_sha", side_effect=[_SHA, "b" * 40]) as head,
            patch(
                "pytools.releaser._run_gh_json_read",
                return_value={
                    "nameWithOwner": "octo/project",
                    "defaultBranchRef": {"name": "master"},
                    "url": "https://github.com/octo/project",
                },
            ),
            patch("pytools.releaser._push_to_remote"),
            patch("pytools.releaser._wait_for_ci") as ci,
            patch("pytools.releaser._check_release_workflow"),
            patch("pytools.releaser._dispatch_release_workflow", return_value=37) as dispatch,
            patch("pytools.releaser._view_run", return_value={"headSha": actual_sha}) as view,
            patch("pytools.releaser._watch_run") as watch,
            patch("pytools.releaser._sync_local_repo") as sync,
        ):
            if actual_sha == _SHA:
                _run_release_flow("PATCH")
                watch.assert_called_once_with(_REPO, 37)
                sync.assert_called_once()
            else:
                with pytest.raises(_ReleaserError, match="コミットが一致しません"):
                    _run_release_flow("PATCH")
                watch.assert_not_called()
                sync.assert_not_called()
        head.assert_called_once()
        ci.assert_called_once_with(tmp_path, _TARGET)
        dispatch.assert_called_once_with(_TARGET, "PATCH")
        view.assert_called_once_with(_REPO, 37)


def test_dispatch_binds_repo_ref_commit_and_response_run() -> None:
    response = _completed_process(stdout='{"workflow_run_id": 37}')
    with patch("pytools.releaser._run_release_command", return_value=response) as run:
        assert _dispatch_release_workflow(_TARGET, "PATCH") == 37
    argv = run.call_args.args[0]
    assert "/repos/octo/project/actions/workflows/release.yaml/dispatches" in argv
    assert argv[argv.index("--hostname") + 1] == "github.com"
    assert json.loads(run.call_args.kwargs["input_text"]) == {
        "ref": "master",
        "inputs": {"bump": "PATCH", "expected_sha": _SHA},
        "return_run_details": True,
    }


@pytest.mark.parametrize("response", ["", "{}", '{"workflow_run_id": true}', '{"workflow_run_id": 0}'])
def test_dispatch_does_not_fall_back_or_retry_without_run_id(response: str) -> None:
    with (
        patch("pytools.releaser._run_release_command", return_value=_completed_process(stdout=response)) as run,
        pytest.raises(_ReleaserError, match="確認前に再dispatchしない"),
    ):
        _dispatch_release_workflow(_TARGET, "PATCH")
    run.assert_called_once()


@pytest.mark.parametrize(
    ("failure", "diagnostic"),
    [
        (subprocess.TimeoutExpired("gh api", 30), "時間切れ"),
        (process_tree.ReclaimError(["PID 123"], [], context="試験"), "子プロセスを回収できません.*PID 123"),
    ],
)
def test_dispatch_does_not_retry_after_timeout(failure: Exception, diagnostic: str) -> None:
    with (
        patch("pytools.releaser._run_release_command", side_effect=failure) as run,
        pytest.raises(_ReleaserError, match=diagnostic + ".*確認前に再dispatchしない") as error,
    ):
        _dispatch_release_workflow(_TARGET, "PATCH")
    run.assert_called_once()
    assert "呼出元を再実行" not in str(error.value)


def _ci_run(run_id: int, event: str, conclusion: str, name: str = "CI") -> dict[str, object]:
    status = "completed" if conclusion else "in_progress"
    return {
        "databaseId": run_id,
        "workflowName": name,
        "status": status,
        "conclusion": conclusion,
        "event": event,
        "headSha": _SHA,
    }


def _wait_for_ci_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *responses: list[dict[str, object]] | None, error: str = "gh: 接続できない"
) -> list[tuple[object, ...]]:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yaml").touch()
    queries: list[tuple[object, ...]] = []
    clock = [0.0]

    def fetch(*target: object, **_kwargs: object) -> RunDiscovery:
        queries.append(target[:3])
        if (runs := responses[min(len(queries), len(responses)) - 1]) is None:
            raise RunListError(error)
        return RunDiscovery(runs)

    monkeypatch.setattr(releaser, "_get_release_workflow_name", lambda _target: "Release")
    monkeypatch.setattr(wait_ci_forge, "gh_wait_runs", fetch)
    monkeypatch.setattr(releaser.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(releaser.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    _wait_for_ci(tmp_path, _TARGET)
    return queries


@pytest.mark.parametrize("event", ["schedule", "workflow_run"])
@pytest.mark.parametrize("name", ["CI", "Audit"])
@pytest.mark.parametrize("conclusion", ["failure", ""])
def test_ci_ignores_runs_not_started_by_the_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str, name: str, conclusion: str
) -> None:
    runs = [_ci_run(2, event, conclusion, name), _ci_run(1, "push", "success")]
    queries = _wait_for_ci_with(tmp_path, monkeypatch, runs)
    assert queries == [(_REPO, "refs/heads/master", _SHA)]


@pytest.mark.parametrize("event", ["push", "pull_request", "workflow_dispatch", "unknown_event"])
def test_ci_failure_of_the_commit_stops_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str) -> None:
    runs = [_ci_run(2, "schedule", "success"), _ci_run(1, event, "failure")]
    with pytest.raises(_ReleaserError, match="CI: failure"):
        _wait_for_ci_with(tmp_path, monkeypatch, runs)


def test_ci_waits_for_registration_behind_scheduled_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scheduled = _ci_run(1, "schedule", "success")
    with pytest.raises(_ReleaserError, match="CI: failure"):
        _wait_for_ci_with(tmp_path, monkeypatch, [scheduled], [scheduled, _ci_run(2, "push", "failure")])


def test_ci_with_only_scheduled_run_warns_after_registration_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    queries = _wait_for_ci_with(tmp_path, monkeypatch, [_ci_run(1, "schedule", "success")])
    assert len(queries) == 13
    assert "CI runが見つかりません" in caplog.text


@pytest.mark.parametrize(
    ("runs", "error"),
    [
        ([("push", "cancelled", 1), ("push", "success", 2)], None),
        ([("push", "failure", 1), ("push", "success", 2)], "CI: failure"),
        ([("push", "skipped", 1)], "CI: skipped"),
        ([("push", "neutral", 1)], "CI: neutral"),
        ([("push", "action_required", 1)], "CI: action_required"),
    ],
)
def test_ci_result_of_the_commit_is_judged_by_the_shared_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs: list[tuple[str, str, int]], error: str | None
) -> None:
    rows = [_ci_run(run_id, event, conclusion) for event, conclusion, run_id in runs]
    if error is None:
        _wait_for_ci_with(tmp_path, monkeypatch, rows)
        return
    with pytest.raises(_ReleaserError, match=error):
        _wait_for_ci_with(tmp_path, monkeypatch, rows)


def test_ci_query_failure_recovers_or_stops_the_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(_wait_for_ci_with(tmp_path, monkeypatch, None, None, [_ci_run(1, "push", "success")])) == 3
    shutil.rmtree(tmp_path / ".github")
    with pytest.raises(_ReleaserError, match="CI runを取得できません.*接続できない"):
        _wait_for_ci_with(tmp_path, monkeypatch, None)


def test_ci_query_waits_out_a_rate_limit_until_the_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    running, done = [_ci_run(1, "push", "")], [_ci_run(1, "push", "success")]
    assert len(_wait_for_ci_with(tmp_path, monkeypatch, running, *[None] * 5, done, error=_LIMITED)) == 7
    shutil.rmtree(tmp_path / ".github")
    with pytest.raises(_ReleaserError, match="利用制限") as error:
        _wait_for_ci_with(tmp_path, monkeypatch, None, error=_LIMITED)
    assert "gh auth status" not in str(error.value)


@pytest.mark.usefixtures("_mock_gh_read_entry")
@pytest.mark.parametrize("recovers", [True, False])
def test_release_run_is_followed_through_a_rate_limit(monkeypatch: pytest.MonkeyPatch, *, recovers: bool) -> None:
    clock, refused = [0.0], [0]

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[2] == "watch":
            return _completed_process(returncode=1)
        if recovers and refused[0] == 5:
            return _completed_process(stdout='{"status": "completed", "conclusion": "success"}')
        refused[0] += 1
        return _completed_process(returncode=1, stderr=_LIMITED)

    monkeypatch.setattr(releaser.subprocess, "run", run)
    monkeypatch.setattr(releaser.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(releaser.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    if recovers:
        _watch_run(_REPO, 42)
        return
    with pytest.raises(_ReleaserError, match="利用制限.*再dispatchしない") as error:
        _watch_run(_REPO, 42)
    assert "gh auth status" not in str(error.value) and refused[0] >= 5


def test_ci_does_not_wait_for_the_release_workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [_ci_run(1, "push", "success"), _ci_run(2, "workflow_dispatch", "failure", "Release")]
    assert len(_wait_for_ci_with(tmp_path, monkeypatch, runs)) == 1


def test_ci_skip_does_not_resolve_a_new_commit(tmp_path: Path) -> None:
    with patch("pytools.releaser._get_head_sha") as head:
        _wait_for_ci(tmp_path, _TARGET)
    head.assert_not_called()


def _completed_process(
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


def _upper_bound(_lower: float, upper: float) -> float:
    return upper


def test_sync_local_repo_ignores_unreachable_extra_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    upstream_work = tmp_path / "upstream-work"
    setup_git_repo(upstream_work)
    make_commit(upstream_work, "first")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", str(origin), str(local)], check=True)
    subprocess.run(["git", "-C", str(local), "config", "fetch.all", "true"], check=True)
    subprocess.run(["git", "-C", str(local), "remote", "add", "offline", str(tmp_path / "missing.git")], check=True)
    make_commit(upstream_work, "second")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    monkeypatch.chdir(local)

    _sync_local_repo()

    local_head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    origin_head = subprocess.run(
        ["git", "-C", str(origin), "rev-parse", "master"], capture_output=True, text=True, check=True
    ).stdout
    assert local_head == origin_head


def test_sync_local_repo_fetches_upstream_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    upstream = tmp_path / "up.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(upstream)], check=True)
    work = tmp_path / "work"
    setup_git_repo(work)
    make_commit(work, "first")
    for remote in (origin, upstream):
        subprocess.run(["git", "-C", str(work), "push", "-q", str(remote), "master"], check=True)
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", str(origin), str(local)], check=True)
    subprocess.run(["git", "-C", str(local), "remote", "add", "upstream", str(upstream)], check=True)
    subprocess.run(["git", "-C", str(local), "fetch", "-q", "upstream"], check=True)
    subprocess.run(["git", "-C", str(local), "branch", "-q", "--set-upstream-to=upstream/master", "master"], check=True)

    make_commit(work, "second")
    subprocess.run(["git", "-C", str(work), "push", "-q", str(upstream), "master"], check=True)
    monkeypatch.chdir(local)

    _sync_local_repo()

    local_head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    upstream_head = subprocess.run(
        ["git", "-C", str(upstream), "rev-parse", "master"], capture_output=True, text=True, check=True
    ).stdout
    assert local_head == upstream_head


def test_sync_local_repo_without_upstream_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local = tmp_path / "local"
    setup_git_repo(local)
    make_commit(local, "first")
    head = subprocess.run(["git", "-C", str(local), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    monkeypatch.chdir(local)

    with pytest.raises(_ReleaserError, match="上流ブランチが設定されていない"):
        _sync_local_repo()

    assert subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout == head


def _stale_lock_sync_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    upstream_work = tmp_path / "upstream-work"
    setup_git_repo(upstream_work)
    make_commit(upstream_work, "first")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", str(origin), str(local)], check=True)
    make_commit(upstream_work, "second")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    monkeypatch.chdir(local)
    monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([]))
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.02)
    monkeypatch.setattr(stale_lock, "POLL_MAX_SECONDS", 0.05)
    monkeypatch.setattr(stale_lock, "DEFAULT_WAIT_SECONDS", 0.5)
    return local / ".git" / "index.lock"


def test_sync_local_repo_recovers_from_stale_index_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = _stale_lock_sync_setup(tmp_path, monkeypatch)
    lock.write_bytes(b"")
    context = stale_lock.LockContext(
        git_operation=lambda: False,
        scan_git=stale_lock.ProcessScan,
        scan_updaters=stale_lock.ProcessScan,
    )
    monkeypatch.setattr(stale_lock, "command_context", lambda *_args, **_kwargs: context)

    _sync_local_repo()

    assert not lock.exists()
    local_head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    upstream_head = subprocess.run(["git", "rev-parse", "@{upstream}"], capture_output=True, text=True, check=True).stdout
    assert local_head == upstream_head


def test_sync_local_repo_keeps_lock_of_live_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = _stale_lock_sync_setup(tmp_path, monkeypatch)
    lock.write_bytes(b"")
    stale_lock.write_record(lock.parent, lock.with_name("index"), lock.stat())

    with pytest.raises(subprocess.CalledProcessError):
        _sync_local_repo()

    assert lock.exists()
    assert "回収しませんでした" in capsys.readouterr().err


@pytest.mark.parametrize("status", ["", " M tracked.txt\n", "?? notes.txt\n"])
def test_release_requires_clean_worktree_without_suggesting_shared_stash(status: str) -> None:
    result = subprocess.CompletedProcess(["git", "status", "--porcelain"], returncode=0, stdout=status)
    with patch("pytools.releaser.subprocess.run", return_value=result) as run:
        if status:
            with pytest.raises(_ReleaserError) as error:
                _ensure_clean_working_tree()
            assert "コミット" in str(error.value) and "専用worktree" in str(error.value)
            assert "stash" not in str(error.value)
        else:
            _ensure_clean_working_tree()
    assert run.call_args.args == (["git", "status", "--porcelain"],)
