import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from agent_toolkit._git import stale_lock
from agent_toolkit._testing import git_repository

from pytools import releaser
from pytools.releaser import (
    _build_parser,
    _check_runs_success,
    _dispatch_release_workflow,
    _ensure_clean_working_tree,
    _list_runs_for_commit,
    _ReleaserError,
    _ReleaseTarget,
    _run_release_flow,
    _sync_local_repo,
    _validate_release_workflow_dict,
    _wait_for_ci,
    _watch_run,
    main,
)

_REPO = "github.com/octo/project"
_SHA = "a" * 40
_TARGET = _ReleaseTarget("github.com", "octo/project", "master", _SHA)


@pytest.mark.parametrize("collision", ["none", "tag", "branch"])
def test_default_branch_ignores_other_ref_namespaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collision: str) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="develop", commit_message="base")
    git_repository.run_git(repo, "remote", "add", "origin", str(repo))
    git_repository.run_git(repo, "fetch", "origin")
    git_repository.run_git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
    if collision == "tag":
        git_repository.run_git(repo, "tag", "origin/develop")
    if collision == "branch":
        git_repository.run_git(repo, "branch", "origin/develop")
    original = subprocess.run

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return original(command, cwd=repo, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    assert releaser._get_default_branch() == "develop"  # noqa: SLF001  # pylint: disable=protected-access


class TestValidateReleaseWorkflow:
    @staticmethod
    def _build_valid_data() -> dict:
        return {
            "on": {
                "workflow_dispatch": {
                    "inputs": {
                        "expected_sha": {"type": "string", "required": True},
                        "bump": {
                            "options": ["PATCH", "MINOR", "MAJOR"],
                        },
                    },
                },
            },
        }

    def test_valid(self) -> None:
        _validate_release_workflow_dict(self._build_valid_data())

    def test_yaml_on_becomes_true_key(self) -> None:
        text = (
            "on:\n"
            "  workflow_dispatch:\n"
            "    inputs:\n"
            "      expected_sha:\n"
            "        type: string\n"
            "        required: true\n"
            "      bump:\n"
            "        options:\n"
            "          - PATCH\n"
            "          - MINOR\n"
            "          - MAJOR\n"
        )
        data = yaml.safe_load(text)
        _validate_release_workflow_dict(data)

    def test_top_level_not_dict(self) -> None:
        with pytest.raises(_ReleaserError, match="マップ"):
            _validate_release_workflow_dict(None)

    def test_missing_workflow_dispatch(self) -> None:
        data = {"on": {"push": {"branches": ["master"]}}}
        with pytest.raises(_ReleaserError, match="workflow_dispatch"):
            _validate_release_workflow_dict(data)

    def test_missing_bump(self) -> None:
        data: dict[str, Any] = {"on": {"workflow_dispatch": {"inputs": {"other": {}}}}}
        with pytest.raises(_ReleaserError, match="bump"):
            _validate_release_workflow_dict(data)

    def test_missing_required_option(self) -> None:
        data = self._build_valid_data()
        data["on"]["workflow_dispatch"]["inputs"]["bump"]["options"] = ["PATCH", "MINOR"]
        with pytest.raises(_ReleaserError, match="MAJOR"):
            _validate_release_workflow_dict(data)

    def test_old_receiver_is_not_dispatched(self) -> None:
        data = self._build_valid_data()
        del data["on"]["workflow_dispatch"]["inputs"]["expected_sha"]
        with pytest.raises(_ReleaserError, match="expected_sha"):
            _validate_release_workflow_dict(data)

    def test_options_not_list(self) -> None:
        data = self._build_valid_data()
        data["on"]["workflow_dispatch"]["inputs"]["bump"]["options"] = "PATCH"
        with pytest.raises(_ReleaserError, match="options"):
            _validate_release_workflow_dict(data)


class TestParser:
    def test_bump_lowercase_accepted(self) -> None:
        args = _build_parser().parse_args(["patch"])
        assert args.bump == "patch"

    def test_bump_optional(self) -> None:
        args = _build_parser().parse_args([])
        assert args.bump is None

    def test_bump_invalid_rejected(self) -> None:
        with pytest.raises(SystemExit):
            _build_parser().parse_args(["unknown"])


class TestMainSmoke:
    def test_no_args_with_tag(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _make_commit(tmp_path, "first")
        subprocess.run(["git", "-C", str(tmp_path), "tag", "v0.1.0"], check=True)
        _make_commit(tmp_path, "second")
        with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "v0.1.0" in captured.out
        assert "second" in captured.out

    def test_no_args_without_tag(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _make_commit(tmp_path, "init")
        with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "見つかりません" in captured.out

    def test_expected_error_has_no_traceback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["releaser", "patch"])
        with (
            patch("pytools.releaser._run_release_flow", side_effect=_ReleaserError("API取得失敗")),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "Traceback" not in captured.out
        assert "Traceback" not in captured.err


class TestGhReadPolicy:
    """GitHub読取コマンドの再試行契約を検証する。"""

    @pytest.mark.parametrize(
        "stderr",
        [
            "HTTP 500",
            "HTTP 599",
            "request timeout",
            "request timed out",
            "connection reset",
            "connection refused",
            "temporary failure",
            "TLS handshake timeout",
            "unexpected EOF",
        ],
    )
    def test_transient_commit_list_failure_recovers(self, stderr: str) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1, stderr=stderr),
            _completed_process(stdout='[{"databaseId": 2}]'),
        ]
        with patch("pytools.releaser.subprocess.run", side_effect=results) as run:
            runs = _list_runs_for_commit(
                _REPO,
                _SHA,
                attempts=2,
                timeout=7,
                sleep=sleeps.append,
                random_uniform=_upper_bound,
            )
        assert runs == [{"databaseId": 2}]
        assert sleeps == [1.0]
        assert run.call_count == 2
        assert run.call_args_list[0].kwargs["timeout"] == 7

    def test_timeout_for_commit_list_recovers(self) -> None:
        sleeps: list[float] = []
        results = [
            subprocess.TimeoutExpired(["gh", "run", "list"], 4, stderr=b"HTTP 502"),
            _completed_process(stdout='[{"databaseId": 3}]'),
        ]
        with patch("pytools.releaser.subprocess.run", side_effect=results):
            runs = _list_runs_for_commit(
                _REPO,
                _SHA,
                attempts=2,
                timeout=4,
                sleep=sleeps.append,
                random_uniform=_upper_bound,
            )
        assert runs == [{"databaseId": 3}]
        assert sleeps == [1.0]

    def test_permanent_failure_is_not_retried(self) -> None:
        with (
            patch(
                "pytools.releaser.subprocess.run",
                return_value=_completed_process(returncode=1, stderr="HTTP 404: Not Found"),
            ) as run,
            pytest.raises(_ReleaserError, match="HTTP 404: Not Found"),
        ):
            _list_runs_for_commit(_REPO, _SHA, attempts=3)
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
        ):
            _list_runs_for_commit(
                _REPO,
                _SHA,
                sleep=sleeps.append,
                random_uniform=_upper_bound,
            )
        assert sleeps == [1.0, 2.0]

    def test_invalid_json_is_not_retried_and_preserves_stderr(self) -> None:
        with (
            patch(
                "pytools.releaser.subprocess.run",
                return_value=_completed_process(stdout="not-json", stderr="response parse context"),
            ) as run,
            pytest.raises(_ReleaserError, match="response parse context"),
        ):
            _list_runs_for_commit(_REPO, _SHA, attempts=3)
        assert run.call_count == 1


class TestCheckRunsSuccess:
    """CI失敗時の次操作を検証する。"""

    def test_failure_guides_job_logs_with_escape_sequences(self) -> None:
        expected_command = "gh api repos/<owner>/<repo>/actions/jobs/<job ID>/logs --allow-escape-sequences"
        with pytest.raises(_ReleaserError) as exc_info:
            _check_runs_success(
                [
                    {
                        "databaseId": 1,
                        "workflowName": "CI",
                        "conclusion": "failure",
                    }
                ]
            )
        assert expected_command in str(exc_info.value)


class TestWatchRun:
    """watch失敗後のrun状態判定を検証する。"""

    @pytest.mark.parametrize("conclusion", ["success", "skipped", "neutral"])
    def test_transient_view_failure_recovers_completed_success(self, conclusion: str) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(returncode=1, stderr="HTTP 500"),
            _completed_process(stdout=f'{{"status": "completed", "conclusion": "{conclusion}"}}'),
        ]
        with patch("pytools.releaser.subprocess.run", side_effect=results) as run:
            _watch_run(
                _REPO,
                42,
                attempts=2,
                timeout=6,
                sleep=sleeps.append,
                random_uniform=_upper_bound,
            )
        assert run.call_count == 3
        assert sleeps == [1.0]
        assert run.call_args_list[1].kwargs["timeout"] == 6

    def test_view_not_found_right_after_dispatch_recovers(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(returncode=1, stderr="failed to get run: HTTP 404: Not Found"),
            _completed_process(stdout='{"status": "completed", "conclusion": "success"}'),
        ]
        with patch("pytools.releaser.subprocess.run", side_effect=results) as run:
            _watch_run(_REPO, 42, attempts=2, sleep=sleeps.append, random_uniform=_upper_bound)
        assert run.call_count == 3
        assert sleeps == [1.0]

    def test_completed_failure_guides_job_logs_with_escape_sequences(self) -> None:
        expected_command = "gh api repos/<owner>/<repo>/actions/jobs/<job ID>/logs --allow-escape-sequences"
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "completed", "conclusion": "failure"}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match="conclusion=failure") as exc_info,
        ):
            _watch_run(_REPO, 42)
        assert expected_command in str(exc_info.value)

    def test_incomplete_run_restarts_watch(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "in_progress", "conclusion": null}'),
            _completed_process(),
        ]
        with patch("pytools.releaser.subprocess.run", side_effect=results) as run:
            _watch_run(_REPO, 42, sleep=sleeps.append, random_uniform=_upper_bound)
        watch_calls = [call for call in run.call_args_list if call.args[0][2] == "watch"]
        assert len(watch_calls) == 2
        assert [call.args[0] for call in watch_calls] == [
            ["gh", "run", "watch", "42", f"--repo={_REPO}", "--compact", "--exit-status"],
            ["gh", "run", "watch", "42", f"--repo={_REPO}", "--compact", "--exit-status"],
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
    with patch("pytools.releaser.subprocess.run", return_value=_completed_process(stdout='{"workflow_run_id": 37}')) as run:
        assert _dispatch_release_workflow(_TARGET, "PATCH") == 37
    argv = run.call_args.args[0]
    assert "/repos/octo/project/actions/workflows/release.yaml/dispatches" in argv
    assert argv[argv.index("--hostname") + 1] == "github.com"
    assert json.loads(run.call_args.kwargs["input"]) == {
        "ref": "master",
        "inputs": {"bump": "PATCH", "expected_sha": _SHA},
        "return_run_details": True,
    }


@pytest.mark.parametrize("response", ["", "{}", '{"workflow_run_id": true}', '{"workflow_run_id": 0}'])
def test_dispatch_does_not_fall_back_or_retry_without_run_id(response: str) -> None:
    with (
        patch("pytools.releaser.subprocess.run", return_value=_completed_process(stdout=response)) as run,
        pytest.raises(_ReleaserError, match="確認前に再dispatchしない"),
    ):
        _dispatch_release_workflow(_TARGET, "PATCH")
    run.assert_called_once()


def test_ci_queries_the_captured_repo_and_sha(tmp_path: Path) -> None:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yaml").touch()
    with patch(
        "pytools.releaser.subprocess.run",
        side_effect=[
            _completed_process(stdout='{"name": "Release"}'),
            _completed_process(stdout='[{"workflowName": "CI", "status": "completed", "conclusion": "success"}]'),
            _completed_process(stdout='[{"workflowName": "CI", "status": "completed", "conclusion": "success"}]'),
        ],
    ) as run:
        _wait_for_ci(tmp_path, _TARGET)
    assert run.call_count == 3
    for invocation in run.call_args_list[1:]:
        assert f"--repo={_REPO}" in invocation.args[0]
        assert f"--commit={_SHA}" in invocation.args[0]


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


def _setup_git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "master", str(path)], check=True)
    for key, value in [
        ("user.email", "test@example.com"),
        ("user.name", "test"),
        ("commit.gpgsign", "false"),
    ]:
        subprocess.run(["git", "-C", str(path), "config", key, value], check=True)


def _make_commit(path: Path, message: str) -> None:
    subprocess.run(
        ["git", "-C", str(path), "commit", "--allow-empty", "-m", message],
        check=True,
    )


def test_sync_local_repo_ignores_unreachable_extra_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`fetch.all`が有効で到達できない追加リモートがあっても、originから上流branchへfast-forwardする。"""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    upstream_work = tmp_path / "upstream-work"
    _setup_git_repo(upstream_work)
    _make_commit(upstream_work, "first")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", str(origin), str(local)], check=True)
    subprocess.run(["git", "-C", str(local), "config", "fetch.all", "true"], check=True)
    subprocess.run(["git", "-C", str(local), "remote", "add", "offline", str(tmp_path / "missing.git")], check=True)
    _make_commit(upstream_work, "second")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    monkeypatch.chdir(local)

    _sync_local_repo()

    local_head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    origin_head = subprocess.run(
        ["git", "-C", str(origin), "rev-parse", "master"], capture_output=True, text=True, check=True
    ).stdout
    assert local_head == origin_head


def test_sync_local_repo_fetches_upstream_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """upstreamがorigin以外のリモートを指す場合も、そのリモートを取得して上流branchへfast-forwardする。"""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    upstream = tmp_path / "up.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(upstream)], check=True)
    work = tmp_path / "work"
    _setup_git_repo(work)
    _make_commit(work, "first")
    for remote in (origin, upstream):
        subprocess.run(["git", "-C", str(work), "push", "-q", str(remote), "master"], check=True)
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", str(origin), str(local)], check=True)
    subprocess.run(["git", "-C", str(local), "remote", "add", "upstream", str(upstream)], check=True)
    subprocess.run(["git", "-C", str(local), "fetch", "-q", "upstream"], check=True)
    subprocess.run(["git", "-C", str(local), "branch", "-q", "--set-upstream-to=upstream/master", "master"], check=True)

    _make_commit(work, "second")
    subprocess.run(["git", "-C", str(work), "push", "-q", str(upstream), "master"], check=True)
    monkeypatch.chdir(local)

    _sync_local_repo()

    local_head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    upstream_head = subprocess.run(
        ["git", "-C", str(upstream), "rev-parse", "master"], capture_output=True, text=True, check=True
    ).stdout
    assert local_head == upstream_head


def test_sync_local_repo_without_upstream_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """upstreamが未設定のbranchでは、取得とfast-forwardを行わずに同期できない理由を示して終える。"""
    local = tmp_path / "local"
    _setup_git_repo(local)
    _make_commit(local, "first")
    head = subprocess.run(["git", "-C", str(local), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    monkeypatch.chdir(local)

    with pytest.raises(_ReleaserError, match="上流ブランチが設定されていない"):
        _sync_local_repo()

    assert subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout == head


def _stale_lock_sync_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """上流に新しいcommitがあるローカルリポジトリを作り、その`.git/index.lock`のパスを返す。"""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    upstream_work = tmp_path / "upstream-work"
    _setup_git_repo(upstream_work)
    _make_commit(upstream_work, "first")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", str(origin), str(local)], check=True)
    _make_commit(upstream_work, "second")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    monkeypatch.chdir(local)
    monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([]))
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.02)
    monkeypatch.setattr(stale_lock, "POLL_MAX_SECONDS", 0.05)
    monkeypatch.setattr(stale_lock, "DEFAULT_WAIT_SECONDS", 0.5)
    return local / ".git" / "index.lock"


def test_sync_local_repo_recovers_from_stale_index_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """リリース後の同期は、所有者のいない`index.lock`を回収して1回だけ再実行し、上流へ追従する。"""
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
    """生存中の所有者のロックは回収せず、判定結果を標準エラーへ示して失敗する。"""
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
