from __future__ import annotations

import argparse
import pathlib
from typing import Any

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import commit_ci, lane_publish, wait_ci_forge
from agent_toolkit._atk.commit_ci import State
from agent_toolkit._atk.wi import merge_verification
from agent_toolkit._common.next_action import ActionableError

_SHA = "a" * 40
_REPO = "github.com/example/test"

type Row = tuple[str, str, str | None]

_OK: Row = ("push", "completed", "success")


@pytest.fixture(name="forge")
def _forge(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    site: dict[str, Any] = {"runs": [], "suites": [], "suite_runs": [], "jobs": [{"name": "test", "conclusion": "success"}]}

    def page(key: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"total_count": len(rows), key: rows}]

    def query(command: list[str], *_args: object, **_kwargs: object) -> Any:
        if site["runs"] is None:
            raise wait_ci.RunListError("gh: 接続できない")
        if command[:3] == ["gh", "run", "list"]:
            return [
                {"databaseId": number, "name": "CI", "workflowName": "CI", "headSha": _SHA, "url": ""}
                | {"event": event, "status": status, "conclusion": conclusion}
                for number, (event, status, conclusion) in enumerate(site["runs"], 1)
            ]
        endpoint = command[4]
        if "/git/trees/" in endpoint:
            return {"truncated": False, "tree": [{"type": "blob", "path": ".github/workflows/ci.yaml"}]}
        if "/check-runs?" in endpoint:
            return page("check_runs", [])
        if "/check-suites?" in endpoint:
            return page("check_suites", site["suites"])
        if "check_suite_id=" in endpoint:
            return site["suite_runs"] if site["suite_runs"] is None else page("workflow_runs", site["suite_runs"])
        assert "/jobs?" in endpoint
        jobs = [{"id": number, "status": "completed", **job} for number, job in enumerate(site["jobs"], 1)]
        return [{"jobs": jobs}]

    monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", query)
    monkeypatch.setattr(merge_verification, "_declared_github_exclusion", lambda *_args: False)
    return site


def _suite() -> dict[str, Any]:
    return {"id": 7, "app": {"slug": "github-actions"}, "head_sha": _SHA, "head_branch": "main"}


def _suite_run() -> dict[str, Any]:
    return {
        "id": 70,
        "check_suite_id": 7,
        "name": "CI",
        "head_sha": _SHA,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "repository": {"full_name": "example/test"},
    }


def _waited() -> int:
    times = iter(range(1000))
    return wait_ci.wait_for_ci(
        _SHA,
        10.0,
        1.0,
        0.0,
        False,
        10.0,
        repository=_REPO,
        ref="refs/heads/main",
        baseline_ids=frozenset(),
        sleep_fn=lambda _seconds: None,
        now_fn=lambda: float(next(times)),
    )


def _merged() -> str:
    text = f"---\ntarget_repo: {_REPO}\nmerge_branch: main\n---\n\n# 項目\n"
    try:
        merge_verification.check(text, head=_SHA)
    except merge_verification.PendingCiError as error:
        return "running" if error.registered else "unregistered"
    except merge_verification.FailedCiError:
        return "failed"
    except ActionableError:
        return "unavailable"
    return "success"


def _branch_kept() -> str | None:
    args = argparse.Namespace(forge="github", repository=_REPO)
    return lane_publish._ci_in_use(args, pathlib.Path.cwd(), "main", _SHA)


_FAILED = {wait_ci.EXIT_CI_FAILED, wait_ci.EXIT_NEW_FAILURE}
_EXITS = {
    State.SUCCESS: {wait_ci.EXIT_SUCCESS},
    State.FAILURE: _FAILED,
    State.CANCELLED: _FAILED,
    State.SKIPPED: _FAILED,
    State.RUNNING: {wait_ci.EXIT_TIMEOUT},
    State.UNREGISTERED: {wait_ci.EXIT_NO_RUNS},
}


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        pytest.param([_OK], State.SUCCESS, id="success"),
        pytest.param([], State.UNREGISTERED, id="7791545fca-just-pushed"),
        pytest.param([("push", "in_progress", None)], State.RUNNING, id="7791545fca-still-running"),
        pytest.param([_OK, ("workflow_run", "completed", "skipped")], State.SUCCESS, id="14f6885337-other-ci-finished"),
        pytest.param([_OK, ("schedule", "completed", "failure")], State.SUCCESS, id="14f6885337-scheduled"),
        pytest.param([("schedule", "completed", "success")], State.UNREGISTERED, id="14f6885337-only-scheduled"),
        pytest.param([("push", "completed", "cancelled"), _OK], State.SUCCESS, id="1b7f939818-superseded-on-commit"),
        pytest.param([_OK, ("push", "completed", "cancelled")], State.CANCELLED, id="last-run-cancelled"),
        pytest.param([("push", "completed", "failure"), _OK], State.FAILURE, id="failure-stays-after-another-run"),
        pytest.param([("push", "completed", "failure"), ("push", "queued", None)], State.FAILURE, id="failure-before-the-end"),
        pytest.param([("push", "completed", "skipped")], State.SKIPPED, id="nothing-executed"),
        pytest.param([_OK, ("push", "completed", "neutral")], State.SKIPPED, id="partly-not-executed"),
        *(
            pytest.param([("push", "completed", conclusion)], State.FAILURE, id=conclusion)
            for conclusion in ("timed_out", "startup_failure", "stale", "action_required", "future_conclusion")
        ),
    ],
)
def test_every_operation_reads_the_same_runs_the_same_way(forge: dict[str, Any], rows: list[Row], expected: State) -> None:
    forge["runs"] = rows
    result = commit_ci.query("github", _REPO, "main", _SHA, 10.0)
    assert result.state is expected
    assert _waited() in _EXITS[expected]
    merged = {State.SUCCESS: "success", State.RUNNING: "running", State.UNREGISTERED: "unregistered"}
    assert _merged() == merged.get(expected, "failed")
    kept = _branch_kept()
    assert (kept is None) is (expected is not State.UNREGISTERED and not result.running), kept


def test_unlisted_run_is_found_through_its_check_suite(forge: dict[str, Any]) -> None:
    forge.update(suites=[_suite()], suite_runs=[_suite_run()])
    assert commit_ci.query("github", _REPO, "main", _SHA, 10.0).state is State.SUCCESS
    assert (_waited(), _merged(), _branch_kept()) == (wait_ci.EXIT_SUCCESS, "success", None)


def test_suite_without_runs_is_not_read_as_success(forge: dict[str, Any]) -> None:
    forge.update(runs=[_OK], suites=[_suite()])
    assert commit_ci.query("github", _REPO, "main", _SHA, 10.0).state is State.RUNNING
    assert _waited() == wait_ci.EXIT_GH_ERROR
    assert _merged() == "running"
    assert "使用中" in str(_branch_kept())


@pytest.mark.parametrize(
    "broken",
    [{"runs": None}, {"runs": [_OK], "suites": [_suite()], "suite_runs": None}],
    ids=["no-answer", "incomplete-list"],
)
def test_unanswered_query_is_neither_success_nor_failure(forge: dict[str, Any], broken: dict[str, Any]) -> None:
    forge.update(broken)
    with pytest.raises(wait_ci.RunListError):
        commit_ci.query("github", _REPO, "main", _SHA, 10.0)
    assert (_waited(), _merged()) == (wait_ci.EXIT_GH_ERROR, "unavailable")
    assert "照会できない" in str(_branch_kept())


def test_skipped_check_does_not_hide_the_executed_tests(forge: dict[str, Any]) -> None:
    forge.update(runs=[_OK], jobs=[{"name": "test", "conclusion": "success"}, {"name": "skip-check", "conclusion": "skipped"}])
    assert (_waited(), _merged()) == (wait_ci.EXIT_SUCCESS, "success")


def test_cancelled_run_is_replaced_by_a_later_commit_only_when_following() -> None:
    common = {"workflowName": "CI", "event": "push", "status": "completed"}
    runs = [
        {**common, "databaseId": 1, "headSha": "1", "conclusion": "cancelled"},
        {**common, "databaseId": 2, "headSha": "2", "conclusion": "success"},
    ]
    assert commit_ci.judge(commit_ci.counted(runs)) is State.CANCELLED
    assert commit_ci.judge(commit_ci.counted(runs, later_commits=True)) is State.SUCCESS


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        (["success"], State.SUCCESS),
        (["success", "schedule:failed"], State.SUCCESS),
        (["failed", "success"], State.FAILURE),
        (["manual"], State.FAILURE),
        (["running", "success"], State.RUNNING),
        (["canceled"], State.CANCELLED),
        (["skipped"], State.SKIPPED),
        ([], State.UNREGISTERED),
    ],
)
def test_gitlab_pipelines_follow_the_same_rules(monkeypatch: pytest.MonkeyPatch, statuses: list[str], expected: State) -> None:
    pipelines = [
        {"id": number, "sha": _SHA, "source": source or "push", "status": status}
        for number, (source, _, status) in enumerate((value.rpartition(":") for value in statuses), 1)
    ]
    monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", lambda *_args, **_kwargs: pipelines)
    assert commit_ci.query("gitlab", "gitlab.example.com/group/project", "main", _SHA, 10.0).state is expected
