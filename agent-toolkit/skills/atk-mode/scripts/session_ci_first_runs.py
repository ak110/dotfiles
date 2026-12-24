from __future__ import annotations

import collections
import datetime
import subprocess
from collections.abc import Callable, Iterable
from typing import Any

from agent_toolkit._atk import commit_ci
from session_ci_failure_evidence import _github

GithubFn = Callable[..., Any]

LOOKBACK = datetime.timedelta(days=7)

_LIST_LIMIT = 1000

_PAGE_SIZE = 100
_MIN_WINDOW = datetime.timedelta(hours=1)

_OUTCOMES = {
    commit_ci.State.RUNNING: "incomplete",
    commit_ci.State.SUCCESS: "success",
    commit_ci.State.FAILURE: "failure",
    commit_ci.State.CANCELLED: "cancelled",
}


def github_repositories(repo_ids: Iterable[str]) -> list[str]:
    return sorted(
        repo_id.removeprefix("github.com/")
        for repo_id in repo_ids
        if repo_id.startswith("github.com/") and repo_id.count("/") == 2
    )


def _stamp(moment: datetime.datetime) -> str:
    return moment.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _list_window(
    repo: str, start: datetime.datetime, end: datetime.datetime, github: GithubFn
) -> tuple[list[dict[str, Any]], list[str]]:
    endpoint = f"repos/{repo}/actions/runs?event=push&created={_stamp(start)}..{_stamp(end)}&per_page={_PAGE_SIZE}"
    pages: list[dict[str, Any]] = []
    total = 0
    while len(pages) * _PAGE_SIZE < min(total, _LIST_LIMIT) or not pages:
        page = github(f"{endpoint}&page={len(pages) + 1}")
        if not isinstance(page, dict) or not isinstance(page.get("total_count"), int):
            raise ValueError(f"{endpoint}: 想定外の応答")
        pages.append(page)
        total = page["total_count"]
        if not page.get("workflow_runs"):
            break
    if total >= _LIST_LIMIT and end - start > _MIN_WINDOW:
        middle = start + (end - start) / 2
        left, left_issues = _list_window(repo, start, middle, github)
        right, right_issues = _list_window(repo, middle + datetime.timedelta(seconds=1), end, github)
        return left + right, left_issues + right_issues
    runs = [run for page in pages for run in page.get("workflow_runs") or [] if isinstance(run, dict)]
    issues = [f"{_stamp(start)}..{_stamp(end)}: 照会の上限{_LIST_LIMIT}件に到達"] if total >= _LIST_LIMIT else []
    if len(runs) < min(total, _LIST_LIMIT):
        issues.append(f"{_stamp(start)}..{_stamp(end)}: 一覧の{total}件のうち{len(runs)}件しか取得できない")
    return runs, issues


def _created(run: dict[str, Any]) -> datetime.datetime | None:
    value = run.get("created_at")
    try:
        return datetime.datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _group_key(run: dict[str, Any]) -> tuple[Any, ...] | None:
    head_repo = run.get("head_repository")
    key = (
        run.get("workflow_id"),
        run.get("head_sha"),
        run.get("head_branch"),
        head_repo.get("id") if isinstance(head_repo, dict) else None,
    )
    return key if all(value is not None for value in key) and isinstance(run.get("run_number"), int) else None


def _outcome(status: Any, conclusion: Any) -> str:
    return _OUTCOMES.get(commit_ci.run_state({"status": status, "conclusion": conclusion}), "not-performed")


def _first_attempt_outcome(repo: str, run: dict[str, Any], github: GithubFn) -> tuple[str, str | None]:
    """一覧の値は最新の試行のため、再試行されたrunは試行1を照会して最初の試行の結論を返す。
    pyfltr: allow-comment(外部制約)
    """
    if run.get("run_attempt") == 1:
        return _outcome(run.get("status"), run.get("conclusion")), None
    try:
        attempt = github(f"repos/{repo}/actions/runs/{run['id']}/attempts/1")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return "unknown", f"最初の試行の結論を取得できない: {error}"
    if not isinstance(attempt, dict) or attempt.get("run_attempt") != 1:
        return "unknown", "最初の試行の結論を取得できない"
    return _outcome(attempt.get("status"), attempt.get("conclusion")), None


def first_runs(
    repo: str, since: datetime.datetime, until: datetime.datetime, github: GithubFn | None = None
) -> tuple[list[dict[str, Any]], list[str]]:
    github = github or _github
    runs, issues = _list_window(repo, since - LOOKBACK, until, github)
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = collections.defaultdict(list)
    results: list[dict[str, Any]] = []
    for run in runs:
        if run.get("event") != "push":
            continue
        if (key := _group_key(run)) is not None:
            groups[key].append(run)
        elif (created := _created(run)) is not None and since <= created <= until:
            results.append(_unit(repo, run, created, "unknown", "初回の判定に必要な値が欠けている"))
    for group in groups.values():
        first = min(group, key=lambda run: run["run_number"])
        created = _created(first)
        if created is None or not since <= created <= until:
            continue
        outcome, missing = _first_attempt_outcome(repo, first, github)
        if missing is None and issues:
            missing = "実行一覧を全件取得できず先行runの有無を確定できない"
        results.append(_unit(repo, first, created, outcome if missing is None else "unknown", missing))
    return sorted(results, key=lambda unit: (unit["timestamp"], unit["run_url"])), issues


def _unit(repo: str, run: dict[str, Any], created: datetime.datetime, outcome: str, missing: str | None) -> dict[str, Any]:
    unit = {
        "work": f"push:github.com/{repo}:{run.get('head_branch')}:{run.get('head_sha')}:{run.get('name')}",
        "timestamp": created,
        "first_outcome": outcome,
        "latest_outcome": _outcome(run.get("status"), run.get("conclusion")),
        "attempts": run.get("run_attempt"),
        "run_url": f"https://github.com/{repo}/actions/runs/{run.get('id')}",
    }
    if missing is not None:
        unit["rerun_comparison_missing"] = missing
    return unit


def first_pass_groups(
    units: list[dict[str, Any]],
    since: datetime.datetime,
    until: datetime.datetime,
    week_of: Callable[[datetime.datetime], str],
) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for unit in units:
        if not since <= unit["timestamp"] <= until:
            continue
        week = week_of(unit["timestamp"])
        group = groups.setdefault(
            week,
            {
                "kind": "cost-metrics-first-pass",
                "week": week,
                "stage": "ci",
                "since": since.astimezone().isoformat(),
                "until": until.astimezone().isoformat(),
                "first_success_count": 0,
                "observed_count": 0,
                "unknown_count": 0,
                "not_performed_count": 0,
                "cancelled_count": 0,
                "incomplete_count": 0,
                "unresolved_count": 0,
                "units": [],
            },
        )
        outcome = unit["first_outcome"]
        group["observed_count"] += outcome in {"success", "failure"}
        group["first_success_count"] += outcome == "success"
        group["unknown_count"] += outcome == "unknown"
        group["not_performed_count"] += outcome == "not-performed"
        group["cancelled_count"] += outcome == "cancelled"
        group["incomplete_count"] += outcome == "incomplete"
        group["unresolved_count"] += unit["latest_outcome"] != "success"
        group["units"].append({name: value for name, value in unit.items() if name != "timestamp"})
    for group in groups.values():
        count = group["observed_count"]
        group["first_success_ratio"] = group["first_success_count"] / count if count else None
    return list(groups.values())
