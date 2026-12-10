from __future__ import annotations

import datetime
import subprocess
from typing import Any

import pytest
import session_ci_first_runs as first_runs_module

_SINCE = datetime.datetime(2026, 12, 2, 23, 41, 56, tzinfo=datetime.UTC)
_UNTIL = datetime.datetime(2026, 12, 9, 23, 41, 56, tzinfo=datetime.UTC)


def _run(run_id: int, number: int, **fields: Any) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": "CI",
        "workflow_id": 7,
        "run_number": number,
        "run_attempt": 1,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "head_sha": "a" * 40,
        "head_branch": "develop",
        "head_repository": {"id": 31},
        "created_at": "2026-12-05T00:00:00Z",
        "head_commit": {"timestamp": "2026-12-05T00:00:00Z"},
        **fields,
    }


class _GitHub:
    def __init__(self, runs: list[dict[str, Any]], attempts: dict[int, Any] | None = None, total: int | None = None) -> None:
        self.runs = runs
        self.attempts = attempts or {}
        self.total = total
        self.calls: list[str] = []

    def __call__(self, endpoint: str, *, paginate: bool = False) -> Any:
        self.calls.append(endpoint)
        if "/attempts/1" in endpoint:
            run_id = int(endpoint.split("/runs/")[1].split("/")[0])
            attempt = self.attempts[run_id]
            if isinstance(attempt, Exception):
                raise attempt
            return attempt
        assert not paginate
        page = int(endpoint.rsplit("&page=", 1)[1])
        total = len(self.runs) if self.total is None else self.total
        return {"total_count": total, "workflow_runs": self.runs[(page - 1) * 100 : page * 100]}


def _outcomes(github: _GitHub) -> dict[str, str]:
    units, issues = first_runs_module.first_runs("owner/repo", _SINCE, _UNTIL, github)
    assert not issues
    return {unit["run_url"].rsplit("/", 1)[1]: unit["first_outcome"] for unit in units}


def test_later_runs_of_the_same_commit_workflow_and_branch_are_not_first() -> None:
    github = _GitHub(
        [
            _run(2, 11, conclusion="failure"),
            _run(1, 10, conclusion="success"),
            _run(3, 12, head_branch="main"),
            _run(4, 13, workflow_id=8),
            _run(5, 14, head_sha="b" * 40, conclusion="failure"),
            _run(6, 15, head_repository={"id": 99}),
        ]
    )
    assert _outcomes(github) == {"1": "success", "3": "success", "4": "success", "5": "failure", "6": "success"}
    assert "event=push" in github.calls[0]
    assert f"created={first_runs_module._stamp(_SINCE - first_runs_module.LOOKBACK)}.." in github.calls[0]


def test_earlier_run_before_the_period_makes_the_in_period_run_a_rerun() -> None:
    github = _GitHub([_run(1, 10, created_at="2026-11-30T00:00:00Z"), _run(2, 11, conclusion="failure")])
    assert _outcomes(github) == {}


@pytest.mark.parametrize(
    "head_commit",
    [
        pytest.param({"timestamp": "2026-11-01T00:00:00Z"}, id="older-than-lookback"),
        pytest.param(None, id="no-head-commit"),
        pytest.param({}, id="no-timestamp"),
        pytest.param({"timestamp": "yesterday"}, id="malformed"),
        pytest.param({"timestamp": "2026-12-04T00:00:00"}, id="no-offset"),
    ],
)
def test_commit_time_unknown_or_older_than_the_lookback_is_not_settled_as_first(head_commit: Any) -> None:
    github = _GitHub(
        [
            _run(1, 10, head_sha="c" * 40, head_commit=head_commit, conclusion="success"),
            _run(2, 11, head_commit={"timestamp": "2026-12-04T00:00:00Z"}, conclusion="failure"),
        ]
    )
    units, issues = first_runs_module.first_runs("owner/repo", _SINCE, _UNTIL, github)
    assert not issues
    by_id = {unit["run_url"].rsplit("/", 1)[1]: unit for unit in units}
    assert {run_id: unit["first_outcome"] for run_id, unit in by_id.items()} == {"1": "unknown", "2": "failure"}
    assert "rerun_comparison_missing" in by_id["1"]
    assert "rerun_comparison_missing" not in by_id["2"]


def test_retried_run_is_judged_by_its_first_attempt() -> None:
    github = _GitHub(
        [_run(1, 10, run_attempt=2, conclusion="success")],
        attempts={1: {"run_attempt": 1, "status": "completed", "conclusion": "failure"}},
    )
    units, _ = first_runs_module.first_runs("owner/repo", _SINCE, _UNTIL, github)
    assert [(unit["first_outcome"], unit["latest_outcome"], unit["attempts"]) for unit in units] == [("failure", "success", 2)]
    assert github.calls[1] == "repos/owner/repo/actions/runs/1/attempts/1"


@pytest.mark.parametrize("event", ["pull_request", "schedule", "workflow_dispatch", "release", "dynamic"])
def test_runs_of_other_events_are_not_counted(event: str) -> None:
    assert _outcomes(_GitHub([_run(1, 10, event=event)])) == {}


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"conclusion": "cancelled"}, "cancelled"),
        ({"status": "in_progress", "conclusion": None}, "incomplete"),
        ({"conclusion": "timed_out"}, "failure"),
        ({"conclusion": "skipped"}, "not-performed"),
    ],
)
def test_first_attempt_outcome_categories(fields: dict[str, Any], expected: str) -> None:
    assert _outcomes(_GitHub([_run(1, 10, **fields)])) == {"1": expected}


def test_unresolved_first_runs_are_marked_instead_of_counted() -> None:
    github = _GitHub(
        [_run(1, 10, run_attempt=2), _run(2, 11, head_sha="b" * 40, head_repository=None)],
        attempts={1: subprocess.CalledProcessError(1, ["gh"])},
    )
    units, _ = first_runs_module.first_runs("owner/repo", _SINCE, _UNTIL, github)
    assert [(unit["first_outcome"], "rerun_comparison_missing" in unit) for unit in units] == [
        ("unknown", True),
        ("unknown", True),
    ]


def test_capped_listing_splits_the_window_and_reports_what_cannot_be_split() -> None:
    github = _GitHub([_run(1, 10)], total=1000)
    units, issues = first_runs_module.first_runs("owner/repo", _SINCE, _UNTIL, github)
    assert len(github.calls) > 2
    assert issues and all("上限" in issue or "取得できない" in issue for issue in issues)
    assert all(unit["first_outcome"] == "unknown" for unit in units)


def test_first_pass_groups_attach_the_recorded_wait_as_source() -> None:
    github = _GitHub([_run(1, 10, conclusion="failure"), _run(2, 20, head_sha="b" * 40)])
    units, _ = first_runs_module.first_runs("owner/repo", _SINCE, _UNTIL, github)
    sources = {("owner/repo", 1): {"source": "claude:lane:4", "review_tables": ["t.tsv"], "workflow": "process-wi"}}
    groups = first_runs_module.first_pass_groups(units, _SINCE, _UNTIL, sources, lambda _moment: "2026-11-30")
    by_workflow = {group["workflow"]: group for group in groups}
    attributed = by_workflow["process-wi"]
    assert (attributed["observed_count"], attributed["first_success_count"]) == (1, 0)
    (unit,) = attributed["units"]
    assert (unit["source"], unit["review_tables"]) == ("claude:lane:4", ["t.tsv"])
    assert unit["work"] == f"push:github.com/owner/repo:develop:{'a' * 40}:CI"
    (unattributed,) = by_workflow["unknown"]["units"]
    assert (unattributed["first_outcome"], unattributed["source"]) == ("success", None)


def test_listing_is_fetched_one_page_at_a_time() -> None:
    runs = [_run(index, index, head_sha=f"{index:040x}") for index in range(1, 251)]
    github = _GitHub(runs)
    units, issues = first_runs_module.first_runs("owner/repo", _SINCE, _UNTIL, github)
    assert not issues and len(units) == 250
    assert [call.rsplit("&page=", 1)[1] for call in github.calls] == ["1", "2", "3"]
