"""公開CIの初回の実行と成否を、GitHub Actionsの実行一覧から決める。  pyfltr: allow-comment"""

from __future__ import annotations

import collections
import datetime
import re
import subprocess
from collections.abc import Callable, Iterable
from typing import Any

from session_ci_failure_evidence import _github

GithubFn = Callable[..., Any]

LOOKBACK = datetime.timedelta(days=7)
"""同じcommit・workflow・ブランチの先行runを探すため、期間の開始より前へ広げて列挙する幅。  pyfltr: allow-comment"""

_LIST_LIMIT = 1000
"""条件を付けた実行一覧の照会でGitHubが返す件数の上限。超える時は期間を分けて照会する。  pyfltr: allow-comment"""

_PAGE_SIZE = 100
_MIN_WINDOW = datetime.timedelta(hours=1)
_RUN_URL = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/actions/runs/([0-9]+)")


def run_key(url: str) -> tuple[str, int] | None:
    match = _RUN_URL.match(url)
    return (match[1].lower(), int(match[2])) if match else None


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
    # 1回の照会の上限時間に収めるため、`--paginate`で全ページをまとめて取らず1ページずつ照会する。  # pyfltr: allow-comment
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


def _commit_time(run: dict[str, Any]) -> datetime.datetime | None:
    """commitの日時。欠けているか時差のない値・解釈できない値はNone。  pyfltr: allow-comment"""
    commit = run.get("head_commit")
    value = commit.get("timestamp") if isinstance(commit, dict) else None
    try:
        moment = datetime.datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return moment if moment is not None and moment.tzinfo is not None else None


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
    if status != "completed":
        return "incomplete"
    if conclusion == "success":
        return "success"
    if conclusion in {"failure", "timed_out"}:
        return "failure"
    if conclusion == "cancelled":
        return "cancelled"
    return "not-performed"


def _first_attempt_outcome(repo: str, run: dict[str, Any], github: GithubFn) -> tuple[str, str | None]:
    """一覧の値は最新の試行のため、再試行されたrunは試行1を照会して最初の試行の結論を返す。  pyfltr: allow-comment"""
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
    """期間内に作られた初回のrunと、その最初の試行の成否を返す。

    commit・workflow・ブランチ・起動元リポジトリが同じrunのうち実行番号が最小のrunを初回とする。
    先行runは期間の開始の`LOOKBACK`前から探す。
    commitがそれより古いrunと、commitの日時を読めないrunは、探す範囲の外に先行runがありうるため初回を確定しない。
    照会の失敗・上限到達・値の欠落で初回か成否を確定できないrunは、
    `rerun_comparison_missing`に理由を示す。  pyfltr: allow-comment
    """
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
        committed = _commit_time(first)
        if missing is None:
            if committed is None:
                missing = "commitの日時が無いか解釈できず、先行runを探す範囲の外に先行runがあるかを確定できない"
            elif committed < since - LOOKBACK:
                missing = "commitが先行runを探す範囲より古く、範囲の外の先行runの有無を確定できない"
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
    sources: dict[tuple[str, int], dict[str, Any]],
    week_of: Callable[[datetime.datetime], str],
) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for unit in units:
        if not since <= unit["timestamp"] <= until:
            continue
        key = run_key(unit["run_url"])
        source = sources.get(key) if key is not None else None
        workflow = source["workflow"] if source else "unknown"
        week = week_of(unit["timestamp"])
        group = groups.setdefault(
            (week, workflow),
            {
                "kind": "cost-metrics-first-pass",
                "week": week,
                "workflow": workflow,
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
        row = {name: value for name, value in unit.items() if name != "timestamp"}
        row["source"] = source["source"] if source else None
        row["review_tables"] = source["review_tables"] if source else []
        group["units"].append(row)
    for group in groups.values():
        count = group["observed_count"]
        group["first_success_ratio"] = group["first_success_count"] / count if count else None
    return list(groups.values())
