from __future__ import annotations

import dataclasses
import enum
import functools
from collections.abc import Callable, Iterable, Sequence
from typing import Any

lazy from agent_toolkit._atk import wait_ci_forge, wait_ci_records

type Run = dict[str, Any]


class State(enum.StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    HELD = "held"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    RUNNING = "running"
    UNREGISTERED = "unregistered"
    UNKNOWN = "unknown"


_CONCLUSIONS = {
    "success": State.SUCCESS,
    "failure": State.FAILURE,
    "timed_out": State.FAILURE,
    "startup_failure": State.FAILURE,
    "stale": State.FAILURE,
    "action_required": State.HELD,
    "cancelled": State.CANCELLED,
    "skipped": State.SKIPPED,
    "neutral": State.SKIPPED,
}

CONCLUSIVE = frozenset({State.SUCCESS, State.FAILURE, State.HELD, State.UNKNOWN})

# GitHubは、commitのpushと関係なく起動したこれらの実行にも、既定の枝の先端のcommitを付ける。
# pyfltr: allow-comment(外部制約)
_UNRELATED_GITHUB_EVENTS = frozenset(
    {
        "branch_protection_rule",
        "check_run",
        "check_suite",
        "delete",
        "discussion",
        "discussion_comment",
        "fork",
        "gollum",
        "image_version",
        "issue_comment",
        "issues",
        "label",
        "milestone",
        "public",
        "schedule",
        "status",
        "watch",
        "workflow_run",
    }
)
_UNRELATED_GITLAB_SOURCES = frozenset({"schedule"})


def conclusion_state(conclusion: object) -> State:
    return _CONCLUSIONS.get(conclusion, State.UNKNOWN) if isinstance(conclusion, str) else State.UNKNOWN


def run_state(run: Run) -> State:
    return conclusion_state(run.get("conclusion")) if run.get("status") == "completed" else State.RUNNING


def judge(runs: Iterable[Run]) -> State:
    states = {run_state(run) for run in runs}
    if states & {State.FAILURE, State.HELD, State.UNKNOWN}:
        return State.FAILURE
    order = (State.RUNNING, State.CANCELLED, State.SKIPPED, State.SUCCESS)
    return next((state for state in order if state in states), State.UNREGISTERED)


def related(runs: Iterable[Run], forge: str, *, key: str = "event") -> list[Run]:
    unrelated = _UNRELATED_GITLAB_SOURCES if forge == "gitlab" else _UNRELATED_GITHUB_EVENTS
    return [run for run in runs if run.get(key) not in unrelated]


def run_ids(runs: Iterable[Run]) -> set[int]:
    identifiers: set[int] = set()
    for run in runs:
        run_id = run.get("databaseId")
        if not isinstance(run_id, int) or isinstance(run_id, bool):
            raise wait_ci_records.RunListError(f"CI run databaseId is invalid: {run_id!r}")
        identifiers.add(run_id)
    return identifiers


def superseded_ids(runs: Sequence[Run], *, later_commits: bool = False) -> set[int]:
    run_ids(runs)
    superseded = _superseded_on_commit(runs)
    return superseded | _replaced_by_later_commit(runs) if later_commits else superseded


def counted(runs: Sequence[Run], *, later_commits: bool = False) -> list[Run]:
    superseded = superseded_ids(runs, later_commits=later_commits)
    return [
        run
        for run in runs
        if run["databaseId"] not in superseded
        and not (run.get("event") == "dynamic" and run.get("workflowName") == "Dependabot Updates")
    ]


def _superseded_on_commit(runs: Sequence[Run]) -> set[int]:
    """GitHubは同じworkflow・同じcommitへ複数のrunを登録することがあり、workflowの`concurrency`設定により先に登録された
    runが`cancelled`で打ち切られる。
    GitHubの`databaseId`は登録順に増加するため、登録時刻を別途取得せずに先行・後続を決められる。
    pyfltr: allow-comment(外部制約)
    """
    latest: dict[tuple[str, str], int] = {}
    cancelled: list[tuple[tuple[str, str], int]] = []
    for run in runs:
        name, sha = run.get("workflowName"), run.get("headSha")
        if not (isinstance(name, str) and name and isinstance(sha, str) and sha):
            continue
        key, run_id = (name, sha), run["databaseId"]
        latest[key] = max(latest.get(key, run_id), run_id)
        if run.get("conclusion") == "cancelled":
            cancelled.append((key, run_id))
    return {run_id for key, run_id in cancelled if run_id < latest[key]}


def _replaced_by_later_commit(runs: Sequence[Run]) -> set[int]:
    """GitLabの子パイプラインは起動元で親を区別できないため、取り消された親と一緒に外す。
    pyfltr: allow-comment(外部制約)
    """
    groups: dict[tuple[object, object], list[Run]] = {}
    for run in runs:
        workflow_name = run.get("workflowName")
        if workflow_name or "downstreamPipelineIds" in run:
            groups.setdefault((workflow_name, run.get("event")), []).append(run)
    replaced: set[int] = set()
    for group in groups.values():
        latest = max(group, key=lambda run: run["databaseId"])
        for run in group:
            if run.get("conclusion") == "cancelled" and run.get("headSha") != latest.get("headSha"):
                replaced |= {run["databaseId"], *run.get("downstreamPipelineIds", ())}
    return {run["databaseId"] for run in runs if run["databaseId"] in replaced and run.get("conclusion") == "cancelled"}


def as_discovery(result: list[Run] | wait_ci_records.RunDiscovery) -> wait_ci_records.RunDiscovery:
    return result if isinstance(result, wait_ci_records.RunDiscovery) else wait_ci_records.RunDiscovery(result)


def run_list_fn(
    forge: str, repository: str, ref: str, timeout: float, *, allow_unpublished: bool = False
) -> wait_ci_records.WaitRunListFn:
    if forge == "gitlab":
        return functools.partial(
            wait_ci_forge._glab_pipeline_list,
            repository,
            ref,
            subprocess_timeout=timeout,
            select=functools.partial(related, forge="gitlab", key="source"),
        )

    def fetch(sha: str) -> wait_ci_records.RunDiscovery:
        found = wait_ci_forge.gh_wait_runs(repository, ref, sha, timeout, allow_unpublished=allow_unpublished)
        return dataclasses.replace(found, runs=related(found.runs, "github"))

    return fetch


@dataclasses.dataclass(frozen=True)
class CommitCi:
    state: State
    runs: list[Run]

    @property
    def running(self) -> bool:
        return self.state is State.RUNNING or any(run_state(run) is State.RUNNING for run in self.runs)

    def describe(self) -> str:
        return ", ".join(f"{run['databaseId']}:{run.get('status')}/{run.get('conclusion')}" for run in self.runs)


def query(
    forge: str,
    repository: str,
    ref: str,
    sha: str,
    timeout: float,
    *,
    select: Callable[[list[Run]], list[Run]] | None = None,
) -> CommitCi:
    discovery = as_discovery(run_list_fn(forge, repository, ref, timeout)(sha))
    runs = [run for run in counted(discovery.runs) if run.get("headSha") == sha]
    if select is not None:
        runs = select(runs)
    state = judge(runs)
    if state is not State.FAILURE and discovery.issues:
        raise wait_ci_records.RunListError("run候補の取得が不完全: " + "; ".join(discovery.issues))
    if state in {State.SUCCESS, State.SKIPPED, State.CANCELLED} and discovery.pending_registration:
        state = State.RUNNING
    return CommitCi(state, runs)
