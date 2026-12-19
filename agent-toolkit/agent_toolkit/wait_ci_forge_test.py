"""CI待機の主題別テスト。"""

from __future__ import annotations

import json
import locale
import pathlib
import subprocess
import sys
from typing import Any
from unittest import mock

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import config_settings, wait_ci_forge
from agent_toolkit._testing import git_repository as _git_repository_support
from agent_toolkit._testing.wait_ci_support import (
    _all_cancelled,
    _all_success,
    _gh_job_list,
    _gh_run_list,
    _glab_job_list,
    _glab_pipeline_list,
    _normalize_gitlab_pipeline,
    _resolve_forge,
    _run,
    _run_json_command,
)


class TestResolveForge:
    @pytest.fixture(autouse=True)
    def _empty_registry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config_settings, "repository_settings", lambda **_: {})

    def test_explicit_value_is_returned_as_is(self) -> None:
        assert _resolve_forge("gitlab", "owner/repository")[0] == "gitlab"
        assert _resolve_forge("github", "owner/repository")[0] == "github"

    def test_auto_detects_github_from_repository_host(self) -> None:
        """ホスト名のラベルがgithubと一致する場合はgithubと判定する（SSH短縮形式）。"""
        assert _resolve_forge("auto", "git@github.com:o/r.git")[0] == "github"

    def test_auto_detects_github_enterprise_host(self) -> None:
        """GitHub Enterprise Serverの標準的なホスト名もgithubと判定する。"""
        assert _resolve_forge("auto", "https://github.example.com/o/r.git")[0] == "github"

    def test_auto_detects_gitlab_for_self_hosted_host(self) -> None:
        assert _resolve_forge("auto", "https://gitlab.example.com/group/sub/repo.git")[0] == "gitlab"

    def test_auto_detects_gitlab_from_ssh_uri(self) -> None:
        assert _resolve_forge("auto", "ssh://git@gitlab.example.com:2222/group/repo.git")[0] == "gitlab"

    def test_auto_does_not_match_host_label_by_substring(self) -> None:
        with pytest.raises(wait_ci.RunListError):
            _resolve_forge("auto", "https://notgithub.example.com/o/r.git")

    @pytest.mark.parametrize("repository", ["owner/repository", "git@git.example.com:o/r.git", "invalid"])
    def test_auto_returns_none_without_recognized_host(self, repository: str, tmp_path: pathlib.Path) -> None:
        with pytest.raises(wait_ci.RunListError):
            _resolve_forge("auto", repository, cwd=tmp_path)

    @pytest.mark.parametrize(
        ("remotes", "expected"),
        [
            pytest.param({"origin": "git@github.com:Owner/Repo.git"}, "github", id="github-ssh"),
            pytest.param({"origin": "https://gitlab.example.com/owner/repo.git"}, "gitlab", id="gitlab-https"),
            pytest.param({"origin": "git@github.com:other/repo.git"}, None, id="no-matching-remote"),
            pytest.param(
                {"origin": "git@github.com:owner/repo.git", "mirror": "https://gitlab.example.com/owner/repo.git"},
                None,
                id="ambiguous-forges",
            ),
        ],
    )
    def test_auto_resolves_short_repository_from_matching_remote(
        self, tmp_path: pathlib.Path, remotes: dict[str, str], expected: str | None
    ) -> None:
        _git_repository_support.init_repository(tmp_path)
        for name, url in remotes.items():
            _git_repository_support.run_git(tmp_path, "remote", "add", name, url)
        if expected is None:
            with pytest.raises(wait_ci.RunListError):
                _resolve_forge("auto", "owner/repo", cwd=tmp_path)
        else:
            assert _resolve_forge("auto", "owner/repo", cwd=tmp_path) == (
                expected,
                f"{expected}.{'com' if expected == 'github' else 'example.com'}/owner/repo",
            )


class TestNormalizeGitlabPipeline:
    def test_success_maps_to_completed_success(self) -> None:
        record = _normalize_gitlab_pipeline({"id": 7, "status": "success", "name": "build", "sha": "abc"})
        assert record["status"] == "completed"
        assert record["conclusion"] == "success"
        assert record["databaseId"] == 7
        assert record["headSha"] == "abc"

    def test_canceled_spelling_is_converted(self) -> None:
        """GitLabのcanceledをGitHub綴りのcancelledへ変換する。"""
        record = _normalize_gitlab_pipeline({"id": 8, "status": "canceled"})
        assert record["conclusion"] == "cancelled"
        assert _all_cancelled([dict(record)]) is True

    def test_manual_is_completed_and_not_success(self) -> None:
        record = _normalize_gitlab_pipeline({"id": 9, "status": "manual"})
        assert record["status"] == "completed"
        assert _all_success([dict(record)]) is False

    def test_pending_statuses_are_incomplete(self) -> None:
        for status in ("created", "pending", "running", "canceling", "preparing", "scheduled"):
            record = _normalize_gitlab_pipeline({"id": 1, "status": status})
            assert record["status"] != "completed", status

    def test_empty_name_falls_back_to_identifier(self) -> None:
        record = _normalize_gitlab_pipeline({"id": 42, "status": "success", "name": ""})
        assert "42" in str(record["name"])

    def test_unknown_status_is_completed_and_not_success(self) -> None:
        record = _normalize_gitlab_pipeline({"id": 5, "status": "unknown_future_state"})
        assert record["status"] == "completed"
        assert _all_success([dict(record)]) is False


class TestRunJsonCommand:
    """forge CLIのJSON出力をbytes境界でUTF-8として厳格にデコードする。"""

    def test_decodes_utf8_from_binary_subprocess(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """CP932ロケールでもbytes境界からUTF-8の非ASCII JSONを取得する。"""
        code = (
            "import json, sys; "
            "value = chr(0x65e5) + chr(0x672c) + chr(0x8a9e) + chr(0x2014); "
            "sys.stdout.buffer.write(json.dumps({'name': value}, ensure_ascii=False).encode('utf-8'))"
        )
        original_run = subprocess.run
        monkeypatch.setattr(locale, "getencoding", lambda: "cp932")

        def run_binary(
            command: list[str],
            *,
            capture_output: bool,
            check: bool,
            timeout: float,
            **kwargs: Any,
        ) -> subprocess.CompletedProcess[bytes]:
            return original_run(
                command,
                capture_output=capture_output,
                check=check,
                timeout=timeout,
                **kwargs,
            )

        monkeypatch.setattr(subprocess, "run", run_binary)

        payload = _run_json_command([sys.executable, "-c", code], 5.0, "test command")

        assert payload == {"name": "日本語—"}

    def test_non_utf8_output_raises_run_list_error(self) -> None:
        """不正UTF-8をJSON型エラーへ変質させず境界エラーとして返す。"""
        code = "import sys; sys.stdout.buffer.write(bytes([0xff]))"

        with pytest.raises(wait_ci.RunListError, match="UTF-8") as exc_info:
            _run_json_command([sys.executable, "-c", code], 5.0, "test command")

        assert isinstance(exc_info.value.__cause__, UnicodeDecodeError)


class TestGhRunList:
    """GitHub一覧取得がrepository・ref・SHAの全てを明示することを確認する。"""

    @pytest.mark.parametrize(
        ("repository", "ref", "short_ref"),
        [
            ("owner/first", "refs/heads/main", "main"),
            ("owner/second", "refs/heads/release/v2", "release/v2"),
        ],
    )
    def test_command_targets_requested_repository_and_ref(
        self,
        monkeypatch: pytest.MonkeyPatch,
        repository: str,
        ref: str,
        short_ref: str,
    ) -> None:
        calls: list[tuple[list[str], float, str]] = []

        def fake_run_json(command: list[str], timeout: float, description: str) -> list[object]:
            calls.append((command, timeout, description))
            return []

        monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", fake_run_json)
        assert _gh_run_list(repository, ref, "deadbeef", 1.0) == []
        command, timeout, description = calls[0]
        assert command[command.index("--repo") + 1] == repository
        assert command[command.index("--branch") + 1] == short_ref
        assert command[command.index("--commit") + 1] == "deadbeef"
        assert timeout == 1.0
        assert description == "gh run list"


class TestGlabPipelineList:
    def test_command_uses_sha_and_json_output(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[tuple[list[str], float, str]] = []

        def fake_run_json(command: list[str], timeout: float, description: str, **_kwargs: object) -> list[dict[str, object]]:
            calls.append((command, timeout, description))
            return [{"id": 1, "status": "success"}]

        monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", fake_run_json)
        records = _glab_pipeline_list("group/repository", "refs/heads/main", "deadbeef", 1.0)
        command, timeout, description = calls[0]
        assert command[:3] == ["glab", "ci", "list"]
        assert command[command.index("--repo") + 1] == "group/repository"
        assert command[command.index("--ref") + 1] == "main"
        assert "--sha" in command and "deadbeef" in command
        assert command[command.index("-F") + 1] == "json"
        assert timeout == 1.0
        assert description == "glab ci list"
        assert records[0]["conclusion"] == "success"

    def test_non_zero_exit_raises_run_list_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"boom"),
        )
        with pytest.raises(wait_ci.RunListError):
            _glab_pipeline_list("group/repository", "refs/heads/main", "deadbeef", 1.0)

    def test_unexpected_shape_raises_run_list_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=b'{"message":"x"}', stderr=b""),
        )
        with pytest.raises(wait_ci.RunListError):
            _glab_pipeline_list("group/repository", "refs/heads/main", "deadbeef", 1.0)


class TestGhJobList:
    def test_fetches_latest_jobs_from_all_pages(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []
        payload = [
            {"jobs": [{"id": 11, "name": "build", "status": "completed", "conclusion": "success", "html_url": "u1"}]},
            {"jobs": [{"id": 12, "name": "test", "status": "completed", "conclusion": "failure", "html_url": "u2"}]},
        ]

        def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess:
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload).encode(), stderr=b"")

        monkeypatch.setattr(subprocess, "run", fake_run)
        jobs = _gh_job_list("owner/repository", _run(db_id=7), 1.0)
        command = calls[0]
        assert "repos/owner/repository/actions/runs/7/jobs?filter=latest&per_page=100" in command
        assert "--paginate" in command
        assert "--slurp" in command
        assert "--jq" not in command
        assert [job["databaseId"] for job in jobs] == [11, 12]

    def test_custom_host_and_repository_are_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess:
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"[]", stderr=b"")

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert not _gh_job_list("https://github.example.com/owner/repository.git", _run(db_id=7), 1.0)
        assert "repos/owner/repository/actions/runs/7/jobs?filter=latest&per_page=100" in calls[0]
        assert calls[0][calls[0].index("--hostname") + 1] == "github.example.com"

    @pytest.mark.parametrize(
        "payload",
        ["{}", '[{"jobs":{}}]', '[{"other":[]}]', '[{"jobs":[1]}]', "not-json"],
    )
    def test_invalid_response_raises_run_list_error(self, monkeypatch: pytest.MonkeyPatch, payload: str) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=payload.encode(), stderr=b""),
        )
        with pytest.raises(wait_ci.RunListError):
            _gh_job_list("owner/repository", _run(), 1.0)

    def test_invalid_run_id_raises_run_list_error(self) -> None:
        with pytest.raises(wait_ci.RunListError):
            _gh_job_list("owner/repository", {"databaseId": None}, 1.0)

    @pytest.mark.parametrize(
        "side_effect",
        [subprocess.TimeoutExpired("gh", 1.0), FileNotFoundError("gh")],
    )
    def test_command_exception_raises_run_list_error(self, monkeypatch: pytest.MonkeyPatch, side_effect: Exception) -> None:
        monkeypatch.setattr(subprocess, "run", mock.Mock(side_effect=side_effect))
        with pytest.raises(wait_ci.RunListError):
            _gh_job_list("owner/repository", _run(), 1.0)

    def test_non_zero_exit_raises_run_list_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"boom"),
        )
        with pytest.raises(wait_ci.RunListError):
            _gh_job_list("owner/repository", _run(), 1.0)


class TestGlabJobList:
    def test_fetches_all_non_retried_jobs_without_fixed_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []
        payload = [
            {
                "id": 21,
                "name": "build",
                "status": "failed",
                "allow_failure": False,
                "web_url": "u1",
            },
            {
                "id": 22,
                "name": "lint",
                "status": "canceled",
                "allow_failure": True,
                "web_url": "u2",
            },
        ]

        def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess:
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload).encode(), stderr=b"")

        monkeypatch.setattr(subprocess, "run", fake_run)
        jobs = _glab_job_list("group/sub/repository", _run(db_id=8), 1.0)
        command = calls[0]
        assert command[:2] == ["glab", "api"]
        assert "projects/group%2Fsub%2Frepository/pipelines/8/jobs?include_retried=false&per_page=100" in command
        assert "--paginate" in command
        assert not any(item.startswith("--hostname") for item in command)
        assert jobs[0]["conclusion"] == "failure"
        assert jobs[1]["status"] == "cancelled"

    @pytest.mark.parametrize("allow_failure", [None, 0, "false"])
    def test_missing_or_non_bool_allow_failure_raises(self, monkeypatch: pytest.MonkeyPatch, allow_failure: object) -> None:
        item: dict[str, object] = {"id": 21, "name": "build", "status": "failed"}
        if allow_failure is not None:
            item["allow_failure"] = allow_failure
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([item]).encode(), stderr=b""),
        )
        with pytest.raises(wait_ci.RunListError):
            _glab_job_list("group/repository", _run(), 1.0)

    def test_invalid_json_raises_run_list_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=b"not-json", stderr=b""),
        )
        with pytest.raises(wait_ci.RunListError):
            _glab_job_list("group/repository", _run(), 1.0)

    def test_unexpected_shape_raises_run_list_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=b'{"message":"x"}', stderr=b""),
        )
        with pytest.raises(wait_ci.RunListError):
            _glab_job_list("group/repository", _run(), 1.0)


_GH_TEST_SHA = "ab" * 20


def _gh_api_run(run_id: int, **changes: Any) -> dict[str, Any]:
    return {
        "id": run_id,
        "check_suite_id": 30,
        "repository": {"full_name": "owner/repository"},
        "head_sha": _GH_TEST_SHA,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "name": "CI",
        **changes,
    }


def _gh_page(key: str, rows: list[dict[str, Any]], *, total: int | None = None) -> dict[str, Any]:
    return {"total_count": len(rows) if total is None else total, key: rows}


def _gh_suite() -> dict[str, Any]:
    return {
        "id": 30,
        "app": {"slug": "github-actions"},
        "head_sha": _GH_TEST_SHA,
        "head_branch": "main",
    }


def test_wait_discovery_keeps_distinct_push_run_ids_and_ordinary_manual_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(command, _timeout, _description):
        if command[:3] == ["gh", "run", "list"]:
            return [_run(db_id=1), _run(db_id=80, event="workflow_dispatch")]
        assert "--hostname" in command and "github.example.com" in command
        assert command[-2:] == ["--paginate", "--slurp"]
        if "/check-suites?" in command[4]:
            return [_gh_page("check_suites", [_gh_suite()])]
        assert "check_suite_id=30" in command[4]
        return [
            _gh_page("workflow_runs", [_gh_api_run(1), _gh_api_run(2)], total=5),
            _gh_page(
                "workflow_runs",
                [_gh_api_run(3, event="pull_request"), _gh_api_run(4, head_branch="other"), _gh_api_run(5, head_sha="c" * 40)],
                total=5,
            ),
        ]

    monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", run)
    get = wait_ci_forge._waiting_run_list_fn("github", "github.example.com/owner/repository", "refs/heads/main", 10)
    result = get(_GH_TEST_SHA)
    assert isinstance(result, wait_ci_forge.RunDiscovery)
    assert not result.issues
    assert [item["databaseId"] for item in result.runs] == [1, 80, 2]
    assert result.runs[1]["event"] == "workflow_dispatch"


@pytest.mark.parametrize(
    ("problem", "expected_ids", "issue_expected"),
    [
        ("none", [10, 11], False),
        ("primary-limit", [10, 11], True),
        ("bad-count", [10, 11], True),
        ("unlinked", [10], True),
        ("foreign-repo", [10], True),
        ("foreign-sha", [10], True),
        ("foreign-suite", [10], True),
        ("wrong-check-sha", [10], True),
        ("individual-error", [10], True),
        ("off-ref", [10], False),
        ("off-event", [10], False),
    ],
)
def test_wait_discovery_recovers_only_a_fully_matched_check_suite(
    monkeypatch: pytest.MonkeyPatch, problem: str, expected_ids: list[int], issue_expected: bool
) -> None:
    def job(number):
        return {
            "id": number,
            "check_suite": {"id": 30},
            "head_sha": "c" * 40 if problem == "wrong-check-sha" and number == 11 else _GH_TEST_SHA,
            "name": "CI",
            "details_url": (
                "https://github.com/owner/repository/checks"
                if problem == "unlinked" and number == 11
                else f"https://github.com/owner/repository/actions/runs/{number}/job/8"
            ),
        }

    def run(command, _timeout, _description):
        if command[:3] == ["gh", "run", "list"]:
            return []
        endpoint = command[4]
        if "/check-suites?" in endpoint:
            return [_gh_page("check_suites", [_gh_suite()])]
        if "check_suite_id=" in endpoint:
            return [_gh_page("workflow_runs", [], total=1000 if problem == "primary-limit" else 0)]
        if "/check-runs?" in endpoint:
            assert "filter=all" in endpoint and command[-2:] == ["--paginate", "--slurp"]
            return [_gh_page("check_runs", [job(number)], total=3 if problem == "bad-count" else 2) for number in (10, 11)]
        assert endpoint.endswith(("/10", "/11"))
        number = int(endpoint.rsplit("/", 1)[-1])
        if number == 10:
            return _gh_api_run(number)
        if problem == "individual-error":
            raise wait_ci.RunListError("個別照会が失敗")
        patches = {
            "foreign-repo": {"repository": {"full_name": "other/repository"}},
            "foreign-sha": {"head_sha": "c" * 40},
            "foreign-suite": {"check_suite_id": 31},
            "off-ref": {"head_branch": "other"},
            "off-event": {"event": "pull_request"},
        }
        return _gh_api_run(number, **patches.get(problem, {}))

    monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", run)
    get = wait_ci_forge._waiting_run_list_fn("github", "owner/repository", "main", 10)
    result = get(_GH_TEST_SHA)
    assert isinstance(result, wait_ci_forge.RunDiscovery)
    assert [item["databaseId"] for item in result.runs] == expected_ids
    assert bool(result.issues) is issue_expected
    if problem == "primary-limit":
        assert any("上限1000件" in issue for issue in result.issues)


@pytest.mark.parametrize("repeated_run", [10, 999], ids=["same", "conflicting"])
@pytest.mark.parametrize("reverse", [False, True], ids=["original-order", "reverse-order"])
def test_wait_discovery_rejects_overlapping_check_run_pages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, repeated_run: int, reverse: bool
) -> None:
    def check(check_id: int, run_id: int) -> dict[str, Any]:
        return {
            "id": check_id,
            "check_suite": {"id": 30},
            "head_sha": _GH_TEST_SHA,
            "details_url": f"https://github.com/owner/repository/actions/runs/{run_id}/job/{check_id}",
        }

    looked_up: list[int] = []

    def run(command, _timeout, _description):
        if command[:3] == ["gh", "run", "list"]:
            return []
        endpoint = command[4]
        if "/check-suites?" in endpoint:
            return [_gh_page("check_suites", [_gh_suite()])]
        if "check_suite_id=" in endpoint:
            return [_gh_page("workflow_runs", [])]
        if "/check-runs?" in endpoint:
            pages = [
                _gh_page("check_runs", [check(15, repeated_run), check(16, 11)], total=2),
                _gh_page("check_runs", [check(15, 10)], total=2),
            ]
            return pages[::-1] if reverse else pages
        number = int(endpoint.rsplit("/", 1)[-1])
        looked_up.append(number)
        if number == 999:
            raise wait_ci.RunListError("合成の未照合run")
        return _gh_api_run(number)

    monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", run)
    get = wait_ci_forge._waiting_run_list_fn("github", "owner/repository", "main", 10)
    result = get(_GH_TEST_SHA)
    assert isinstance(result, wait_ci_forge.RunDiscovery)
    assert any("重複" in issue for issue in result.issues)
    assert not result.pending_registration
    assert [item["databaseId"] for item in result.runs] == [11]
    assert looked_up == [11]

    path = tmp_path / "baseline.json"
    code = wait_ci.main(
        [
            "--forge=github",
            "--repo=owner/repository",
            "--ref=main",
            "--source-ref=HEAD",
            f"--sha={_GH_TEST_SHA}",
            "--write-baseline",
            str(path),
        ]
    )
    assert code == wait_ci.EXIT_GH_ERROR
    assert not path.exists()
    assert looked_up == [11, 11]


def test_baseline_tolerates_only_an_explicit_unpublished_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    reason = f"No commit found for SHA: {_GH_TEST_SHA} (HTTP 422)"

    def run(command, _timeout, _description):
        if command[:3] == ["gh", "run", "list"]:
            return []
        raise wait_ci.RunListError(reason)

    monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", run)
    args = [
        "--forge=github",
        "--repo=owner/repository",
        "--ref=main",
        "--source-ref=HEAD",
        f"--sha={_GH_TEST_SHA}",
        "--write-baseline",
    ]
    absent = tmp_path / "absent.json"
    assert wait_ci.main([*args, str(absent)]) == wait_ci.EXIT_SUCCESS
    assert json.loads(absent.read_text())["run_ids"] == []

    reason = "authentication failed (HTTP 401)"
    failed = tmp_path / "failed.json"
    assert wait_ci.main([*args, str(failed)]) == wait_ci.EXIT_GH_ERROR
    assert not failed.exists()
