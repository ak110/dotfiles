"""CI待機試験の入力。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._testing import git_repository as _git_repository_support

_resolve_forge = wait_ci._resolve_forge  # pylint: disable=protected-access


_normalize_gitlab_pipeline = wait_ci._normalize_gitlab_pipeline  # pylint: disable=protected-access


_gh_run_list = wait_ci._gh_run_list  # pylint: disable=protected-access


_glab_pipeline_list = wait_ci._glab_pipeline_list  # pylint: disable=protected-access


_gh_job_list = wait_ci._gh_job_list  # pylint: disable=protected-access


_glab_job_list = wait_ci._glab_job_list  # pylint: disable=protected-access


_run_json_command = wait_ci._run_forge_json_command  # pylint: disable=protected-access


_follow_target = wait_ci._follow_target  # pylint: disable=protected-access


_all_cancelled = wait_ci._all_cancelled  # pylint: disable=protected-access


_all_success = wait_ci._all_success  # pylint: disable=protected-access


_github_ci_configured = wait_ci._github_ci_configured  # pylint: disable=protected-access


_FULL_SHA = "a" * 40


def _write_test_baseline(
    path: pathlib.Path,
    *,
    sha: str = _FULL_SHA,
    source_ref: str = "HEAD",
    run_ids: list[int] | None = None,
) -> None:
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "forge": "github",
                "repository": "owner/repository",
                "ref": "refs/heads/main",
                "source_ref": source_ref,
                "sha": sha,
                "run_ids": run_ids or [],
            }
        ),
        encoding="utf-8",
    )


def _main_args(baseline: pathlib.Path, *, sha: str | None = "abc123", source_ref: str = "HEAD") -> list[str]:
    args = [
        "--baseline",
        str(baseline),
        "--forge=github",
        "--repo",
        "owner/repository",
        "--ref",
        "refs/heads/main",
        "--source-ref",
        source_ref,
    ]
    if sha is not None:
        args.append(f"--sha={sha}")
    return args


@pytest.fixture(name="git_repository")
def _git_repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    repository = _git_repository_support.init_repository(tmp_path / "repository", files={"tracked.txt": "first\n"})
    commit_sha = _git_repository_support.commit_all(repository, "first")
    _git_repository_support.run_git(repository, "remote", "add", "upstream", "https://github.com/owner/repository")
    _git_repository_support.run_git(repository, "branch", "source-branch")
    _git_repository_support.run_git(repository, "tag", "lightweight-tag")
    _git_repository_support.run_git(repository, "tag", "-a", "annotated-tag", "-m", "annotated")
    blob_sha = _git_repository_support.run_git(repository, "rev-parse", "HEAD:tracked.txt").stdout.strip()
    _git_repository_support.run_git(repository, "tag", "-a", "non-commit-tag", blob_sha, "-m", "non-commit")
    return repository, commit_sha


def _run_wait(
    run_list_fn,
    *,
    timeout=270.0,
    poll_interval=20.0,
    registration_grace=60.0,
    follow_cancelled=False,
    forge="github",
    job_list_fn=None,
    follow_shas_fn=None,
    follow_target_fn=None,
    baseline_ids=frozenset(),
    repository="owner/repository",
):
    """`follow_shas_fn`は後続SHAの一覧を返す簡略形で、空なら先端が対象SHAのままの応答とする。  pyfltr: allow-comment"""
    if follow_target_fn is None:
        shas_fn = follow_shas_fn or (lambda _b: ["sha2"])

        def follow_target_fn(base):
            shas = tuple(shas_fn(base))
            return wait_ci.FollowTarget("descendant", shas) if shas else wait_ci.FollowTarget("same")

    times = iter(t * 1.0 for t in range(0, 100_000))
    return wait_ci.wait_for_ci(
        "sha1",
        timeout,
        poll_interval,
        registration_grace,
        follow_cancelled,
        10.0,
        repository=repository,
        ref="refs/heads/main",
        baseline_ids=baseline_ids,
        forge=forge,
        sleep_fn=lambda _s: None,
        now_fn=lambda: next(times),
        run_list_fn=run_list_fn,
        job_list_fn=job_list_fn or (lambda _r: []),
        follow_target_fn=follow_target_fn,
    )


def _run(
    name="a",
    status="completed",
    conclusion: str | None = "success",
    db_id=1,
    head_sha="sha1",
    created_at="2026-07-22T00:00:00Z",
    event="push",
    workflow_name: str | None = None,
):
    return {
        "name": name,
        "workflowName": workflow_name or name,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "url": "u",
        "databaseId": db_id,
        "headSha": head_sha,
        "createdAt": created_at,
    }


def _job(
    name="job",
    status="completed",
    conclusion: str | None = "success",
    db_id=10,
    *,
    allow_failure=False,
):
    return {
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "url": "job-url",
        "databaseId": db_id,
        "allowFailure": allow_failure,
    }


def _wait_for_ci_without_runs(repository: str, *, forge: str = "github") -> int:
    """runが1件も登録されない状態で、即時に時間切れとなる待機を実行して終了コードを返す。"""
    return wait_ci.wait_for_ci(
        "sha1",
        10.0,
        1.0,
        0.0,
        False,
        10.0,
        repository=repository,
        ref="refs/heads/main",
        baseline_ids=frozenset(),
        forge=forge,
        now_fn=lambda: 0.0,
        sleep_fn=lambda _seconds: None,
    )


def _next_action(stderr: str) -> str:
    lines = [line.removeprefix("次の操作: ") for line in stderr.splitlines() if line.startswith("次の操作: ")]
    assert len(lines) == 1, stderr
    return lines[0]


def _port_endpoint_options(repository: str) -> list[str]:
    """baselineとSHA待機へ同じrepository・ref・登録猶予・poll間隔を与える。"""
    return [
        "--repo",
        repository,
        "--forge",
        "gitlab",
        "--ref",
        "refs/heads/main",
        "--source-ref",
        "HEAD",
        "--registration-grace",
        "0",
        "--poll-interval",
        "0.01",
    ]


def _assert_port_endpoint(command: list[str], environment: dict[str, str], repository: str, expected_host: str) -> None:
    assert command[0] == "glab"
    assert "--hostname" not in command
    assert environment["GITLAB_HOST"] == expected_host
    assert environment["GITLAB_API_HOST"] == expected_host
    assert environment["GLAB_API_PROTOCOL"] == repository.split(":", 1)[0]
    if command[1:3] == ["ci", "list"]:
        assert command[command.index("--repo") + 1] == repository
