"""待つcommitのpushと関係なく起動し、既定の枝の先端に付いた実行の扱い。  pyfltr: allow-comment"""

from __future__ import annotations

from typing import Any

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import wait_ci_forge
from agent_toolkit._testing.wait_ci_support import _FULL_SHA, _run


def _wait(forge: str) -> int:
    return wait_ci.wait_for_ci(
        _FULL_SHA,
        10.0,
        1.0,
        0.0,
        False,
        10.0,
        repository="group/repository",
        ref="refs/heads/master",
        baseline_ids=frozenset(),
        forge=forge,
        sleep_fn=lambda _seconds: None,
    )


def _github_run(run_id: int, event: str, conclusion: str) -> dict[str, Any]:
    return _run(name=event, db_id=run_id, event=event, conclusion=conclusion, head_sha=_FULL_SHA)


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        pytest.param([("push", "success"), ("workflow_run", "skipped")], wait_ci.EXIT_SUCCESS, id="release-workflow"),
        pytest.param([("push", "success"), ("schedule", "failure")], wait_ci.EXIT_SUCCESS, id="scheduled-audit"),
        pytest.param([("push", "success"), ("issue_comment", "skipped")], wait_ci.EXIT_SUCCESS, id="comment"),
        pytest.param([("push", "failure"), ("workflow_run", "success")], wait_ci.EXIT_CI_FAILED, id="failed-push"),
        pytest.param([("push", "skipped")], wait_ci.EXIT_CI_FAILED, id="skipped-push"),
        pytest.param([("push", "success"), ("workflow_dispatch", "failure")], wait_ci.EXIT_CI_FAILED, id="failed-manual"),
        pytest.param([("push", "success"), ("pull_request", "failure")], wait_ci.EXIT_CI_FAILED, id="failed-pull-request"),
        pytest.param([("push", "success"), ("dynamic", "failure")], wait_ci.EXIT_CI_FAILED, id="failed-code-scanning"),
        pytest.param([("push", "success"), ("future_event", "failure")], wait_ci.EXIT_CI_FAILED, id="failed-unknown"),
        pytest.param([("workflow_run", "success")], wait_ci.EXIT_NO_RUNS, id="no-push-run"),
    ],
)
def test_github_wait_ignores_runs_unrelated_to_the_commit(
    monkeypatch: pytest.MonkeyPatch, runs: list[tuple[str, str]], expected: int
) -> None:
    """別の枝のCIの完了や定時で起動した実行は、GitHubが`master`の先端へ付けても、待つCIの成否に数えない。

    2026-12-04〜24の`master`のCI 71回のうち3回で、CIの間にこの種の実行が付いた。  pyfltr: allow-comment
    """
    rows = [_github_run(number, event, conclusion) for number, (event, conclusion) in enumerate(runs, 1)]

    def query(command: list[str], *_args: object, **_kwargs: object) -> Any:
        if command[:3] == ["gh", "run", "list"]:
            return rows
        endpoint = command[4]
        if "/git/trees/" in endpoint:
            raise wait_ci.RunListError("判定不能")
        if "/check-suites?" in endpoint:
            return [{"total_count": 0, "check_suites": []}]
        assert "/jobs?" in endpoint
        return [{"jobs": []}]

    monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", query)
    assert _wait("github") == expected


@pytest.mark.parametrize(
    ("root_status", "other_source", "expected"),
    [
        ("success", "schedule", wait_ci.EXIT_SUCCESS),
        ("failed", "schedule", wait_ci.EXIT_CI_FAILED),
        ("success", "web", wait_ci.EXIT_CI_FAILED),
        ("success", "merge_request_event", wait_ci.EXIT_CI_FAILED),
    ],
)
def test_gitlab_wait_ignores_scheduled_pipeline_and_its_children(
    monkeypatch: pytest.MonkeyPatch, root_status: str, other_source: str, expected: int
) -> None:
    """定時のパイプラインが作った子は起動元が`parent_pipeline`になるため、親ごと外す。  pyfltr: allow-comment"""
    common = {"project_id": 3, "sha": _FULL_SHA, "ref": "master"}
    root = {"id": 1, "status": root_status, "source": "push", **common}
    other = {"id": 2, "status": "failed", "source": other_source, **common}
    child = {"id": 3, "status": "failed", "source": "parent_pipeline", **common}

    def query(command: list[str], *_args: object, **_kwargs: object) -> Any:
        if command[:3] == ["glab", "ci", "list"]:
            return [root, other]
        endpoint = command[2]
        if "/ci/lint?" in endpoint:
            raise wait_ci.RunListError("判定不能")
        if endpoint.endswith("/pipelines/3"):
            return child
        if "/pipelines/2/bridges?" in endpoint:
            return [{"downstream_pipeline": {"id": 3, "project_id": 3}}]
        assert "/bridges?" in endpoint or "/jobs?" in endpoint
        return []

    monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", query)
    assert _wait("gitlab") == expected
