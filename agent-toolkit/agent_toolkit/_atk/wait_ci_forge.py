"""CI待機で使うforge CLIの照会とGit識別子の解決。"""

from __future__ import annotations

import functools
import os
import pathlib
import re
import subprocess
import time
from typing import Any, Literal, NotRequired, TypedDict
from urllib.parse import quote, urlsplit

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.wait_ci_records import (
    _GH_JSON_FIELDS,
    _INFERRED_GITLAB_HOST,
    FollowTarget,
    GitLabNotFound,
    JobRecord,
    RepositoryTarget,
    RunDiscovery,
    RunListError,
    RunListFn,
    RunRecord,
    WaitRunListFn,
)
from agent_toolkit._common import json_command as _json_command
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command
from agent_toolkit._git import forge_cli as _forge_cli
from agent_toolkit._git import remote as _git_remote


def _parse_repository(repository: str) -> RepositoryTarget:
    try:
        return _git_remote.parse_remote_location(repository)
    except ValueError as error:
        raise RunListError(Check.MISTAKE.explain(f"repository指定が不正: {repository!r}")) from error


def _glab_environment(repository: str) -> dict[str, str]:
    return _forge_cli.glab_environment(repository, inferred_host=_INFERRED_GITLAB_HOST.get())


_HTTP_PORTS = {"http": 80, "https": 443}


def _http_port(target: RepositoryTarget) -> int | None:
    return target.port or _HTTP_PORTS.get(target.protocol or "")


def _matches_local_push_target(forge: str, repository: str, timeout: float) -> bool:
    try:
        target = _parse_repository(
            repository
            if forge != "gitlab"
            else _forge_cli.glab_repository(repository, environment=_glab_environment(repository))
        )
        if forge == "gitlab":
            env = _glab_environment(repository)
            if api_host := env.get("GITLAB_API_HOST"):
                api_protocol = env.get("GLAB_API_PROTOCOL") or env.get("API_PROTOCOL") or "https"
                endpoint = api_host if "://" in api_host else f"{api_protocol}://{api_host}"
                api = _parse_repository(f"{endpoint.rstrip('/')}/{target.project_path}")
                if api.hostname != target.hostname or _http_port(api) != _http_port(target):
                    return False
    except RunListError, ValueError:
        return False
    hostname = target.hostname
    if hostname is None and forge == "github":
        hostname = os.environ.get("GH_HOST") or "github.com"
    if hostname is None:
        return False
    target_port = _http_port(target) if target.protocol in _HTTP_PORTS else None
    if forge == "github" and target.protocol is None:
        target_port = target.port or _HTTP_PORTS["https"]
    names = _git_command.optional_stdout(["remote"], timeout=timeout) or ""
    for name in names.splitlines():
        urls = _git_command.optional_stdout(["remote", "get-url", "--push", "--all", "--", name], timeout=timeout) or ""
        for url in urls.splitlines():
            try:
                remote = _parse_repository(url)
            except RunListError:
                continue
            if remote.hostname is None or remote.hostname.lower() != hostname.lower():
                continue
            if remote.project_path.lower() != target.project_path.lower():
                continue
            if (
                target_port is not None
                and (remote.protocol in _HTTP_PORTS or target.port is not None)
                and (remote.protocol not in _HTTP_PORTS or _http_port(remote) != target_port)
            ):
                continue
            return True
    return False


def _short_ref(ref: str) -> str:
    for prefix in ("refs/heads/", "refs/tags/"):
        if ref.startswith(prefix):
            return ref.removeprefix(prefix)
    return ref


def _gh_run_list(repository: str, ref: str, sha: str, subprocess_timeout: float) -> list[RunRecord]:
    payload = _run_forge_json_command(
        [
            "gh",
            "run",
            "list",
            "--repo",
            repository,
            "--branch",
            _short_ref(ref),
            "--commit",
            sha,
            "--limit",
            "1000",
            "--json",
            _GH_JSON_FIELDS,
        ],
        subprocess_timeout,
        "gh run list",
    )
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise RunListError(f"gh run list returned unexpected JSON shape: {payload!r}")
    return payload


def _gh_wait_api(target: RepositoryTarget, endpoint: str, deadline: float, *, paginate: bool = False) -> Any:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RunListError(f"{endpoint}: GitHubへの照会期限を超過")
    path = "/".join(quote(part, safe="") for part in target.project_path.split("/"))
    command = ["gh", "api", "-X", "GET", f"repos/{path}/{endpoint}"]
    if target.hostname:
        command.extend(("--hostname", target.hostname))
    if paginate:
        command.extend(("--paginate", "--slurp"))
    return _run_forge_json_command(command, remaining, f"gh api {endpoint}")


def _gh_wait_pages(
    target: RepositoryTarget, endpoint: str, key: str, timeout: float, *, limit: int | None = None
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    pages = _gh_wait_api(target, endpoint, timeout, paginate=True)
    if not isinstance(pages, list) or not pages:
        raise RunListError(f"{endpoint}: GitHub APIのページが取得できない")
    rows: dict[int, dict[str, Any]] = {}
    duplicate_checks: set[int] = set()
    totals: set[int] = set()
    issues: list[str] = []
    for page in pages:
        if not isinstance(page, dict) or type(page.get("total_count")) is not int or not isinstance(page.get(key), list):
            issues.append(f"{endpoint}: ページの件数か項目を確認できない")
            continue
        totals.add(page["total_count"])
        for item in page[key]:
            if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] <= 0:
                issues.append(f"{endpoint}: 項目のIDを確認できない")
                continue
            item_id = item["id"]
            if key == "check_runs" and (item_id in rows or item_id in duplicate_checks):
                duplicate_checks.add(item_id)
                rows.pop(item_id, None)
            else:
                rows[item_id] = item
    if duplicate_checks:
        issues.append(f"{endpoint}: 取得したページに重複したcheck runのIDあり")
    if limit is not None and (len(rows) >= limit or any(total >= limit for total in totals)):
        issues.append(f"{endpoint}: 検索上限{limit}件に到達")
    if totals != {len(rows)}:
        issues.append(f"{endpoint}: ページ全体の件数を確認できない")
    return list(rows.values()), tuple(dict.fromkeys(issues))


def _gh_linked_run_id(target: RepositoryTarget, item: dict[str, Any]) -> int | None:
    hostname = target.hostname or os.environ.get("GH_HOST") or "github.com"
    for key in ("details_url", "html_url"):
        if not isinstance(url := item.get(key), str):
            continue
        try:
            location = urlsplit(url)
            match = re.fullmatch(
                rf"/{re.escape(target.project_path)}/actions/runs/([1-9][0-9]*)(?:/job/[0-9]+)?/?",
                location.path,
                flags=re.IGNORECASE,
            )
            if location.scheme == "https" and location.hostname == hostname.lower() and match:
                return int(match[1])
        except ValueError:
            continue
    return None


class _RunFields(TypedDict):
    name: object
    url: object
    conclusion: object
    createdAt: object


class _WorkflowRun(_RunFields):
    databaseId: int
    event: str
    headSha: str
    status: str
    workflowName: object


class _Pipeline(_RunFields):
    databaseId: object
    event: object
    headSha: object
    status: Literal["completed", "in_progress"]
    downstreamPipelineIds: NotRequired[list[int]]


class _Job(TypedDict):
    name: str
    status: str
    conclusion: str | None
    url: object
    databaseId: int
    allowFailure: bool
    checkRunUrl: NotRequired[object]


def _gh_wait_record(item: dict[str, Any], target: RepositoryTarget, suite: int, ref: str, sha: str) -> _WorkflowRun | None:
    repository = item.get("repository")
    if (
        not isinstance(repository, dict)
        or not isinstance(repository.get("full_name"), str)
        or any(not isinstance(item.get(key), str) or not item[key] for key in ("head_sha", "head_branch", "event", "status"))
        or type(item.get("id")) is not int
        or type(item.get("check_suite_id")) is not int
        or item["check_suite_id"] != suite
    ):
        raise RunListError(f"check suite {suite}: workflow runの所属か識別情報を確認できない")
    if (
        repository["full_name"].casefold() != target.project_path.casefold()
        or item["head_sha"].lower() != sha.lower()
        or item["head_branch"] != _short_ref(ref)
        or item["event"] != "push"
    ):
        return None
    return {
        "databaseId": item["id"],
        "name": item.get("display_title") or item.get("name") or "?",
        "workflowName": item.get("name"),
        "event": item["event"],
        "headSha": item["head_sha"],
        "status": item["status"],
        "conclusion": item.get("conclusion"),
        "url": item.get("html_url", ""),
        "createdAt": item.get("created_at"),
    }


def _gh_wait_suite_runs(
    target: RepositoryTarget,
    suite: int,
    ref: str,
    sha: str,
    timeout: float,
) -> RunDiscovery:
    endpoint = f"actions/runs?check_suite_id={suite}&per_page=100"
    try:
        rows, problems = _gh_wait_pages(target, endpoint, "workflow_runs", timeout, limit=1000)
    except RunListError as error:
        rows, problems = [], (str(error),)
    issues = list(problems)
    validated: dict[int, _WorkflowRun] = {}
    for item in rows:
        try:
            if (run := _gh_wait_record(item, target, suite, ref, sha)) is not None:
                validated[run["databaseId"]] = run
        except RunListError as error:
            issues.append(str(error))
    pending_registration: tuple[str, ...] = ()
    if not rows or issues:
        try:
            jobs, problems = _gh_wait_pages(
                target, f"check-suites/{suite}/check-runs?filter=all&per_page=100", "check_runs", timeout, limit=1000
            )
            issues.extend(problems)
            if not rows and not jobs and not issues:
                pending_registration = (f"check suite {suite}: 実行とcheck-runの登録反映待ち",)
            ids: set[int] = set()
            for job in jobs:
                check_suite = job.get("check_suite")
                head_sha = job.get("head_sha")
                if (
                    not isinstance(check_suite, dict)
                    or type(check_suite.get("id")) is not int
                    or check_suite["id"] != suite
                    or not isinstance(head_sha, str)
                    or head_sha.lower() != sha.lower()
                ):
                    issues.append(f"check suite {suite}: check-run {job['id']} の所属suiteかSHAを確認できない")
                    continue
                run_id = _gh_linked_run_id(target, job)
                if run_id is None:
                    issues.append(f"check suite {suite}: check-run {job['id']} のworkflow run IDを確認できない")
                else:
                    ids.add(run_id)
            for run_id in sorted(ids - validated.keys()):
                try:
                    item = _gh_wait_api(target, f"actions/runs/{run_id}", timeout)
                    if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] != run_id:
                        raise RunListError(f"workflow run {run_id}: 個別照会のIDが一致しない")
                    repository = item.get("repository")
                    full_name = repository.get("full_name") if isinstance(repository, dict) else None
                    head_sha = item.get("head_sha")
                    if (
                        not isinstance(full_name, str)
                        or full_name.casefold() != target.project_path.casefold()
                        or not isinstance(head_sha, str)
                        or head_sha.lower() != sha.lower()
                    ):
                        raise RunListError(f"workflow run {run_id}: 個別照会のrepoまたはSHAが一致しない")
                    if (run := _gh_wait_record(item, target, suite, ref, sha)) is not None:
                        validated[run_id] = run
                except RunListError as error:
                    issues.append(str(error))
        except RunListError as error:
            issues.append(str(error))
    return RunDiscovery([dict(run) for run in validated.values()], tuple(dict.fromkeys(issues)), pending_registration)


def _gh_wait_runs(repository: str, ref: str, sha: str, timeout: float, *, allow_unpublished: bool) -> RunDiscovery:
    target = _parse_repository(repository)
    deadline = time.monotonic() + timeout
    if target.project_path.count("/") != 1:
        raise RunListError(Check.MISTAKE.explain(f"GitHubのrepository指定が不正: {repository!r}"))
    issues: list[str] = []
    try:
        ordinary = _gh_run_list(repository, ref, sha, timeout)
        if len(ordinary) >= 1000:
            issues.append("gh run list: 検索上限1000件に到達")
    except RunListError as error:
        ordinary = []
        issues.append(str(error))
    candidates: dict[int, RunRecord] = {}
    for item in ordinary:
        run_id = item.get("databaseId")
        if type(run_id) is not int or run_id <= 0:
            issues.append("gh run list: workflow runのIDを確認できない")
            continue
        candidates.setdefault(run_id, item)
    try:
        suites, problems = _gh_wait_pages(target, f"commits/{sha}/check-suites?per_page=100", "check_suites", deadline)
    except RunListError as error:
        if allow_unpublished and not issues and not candidates and f"No commit found for SHA: {sha} (HTTP 422)" in str(error):
            return RunDiscovery([])
        return RunDiscovery(list(candidates.values()), (*issues, str(error)))
    issues.extend(problems)
    pending_registration: list[str] = []
    for suite in suites:
        app = suite.get("app")
        if not isinstance(app, dict) or not isinstance(app.get("slug"), str):
            issues.append(f"check suite {suite['id']}: 発行元を確認できない")
            continue
        if app["slug"] != "github-actions":
            continue
        if not isinstance(suite.get("head_sha"), str) or not isinstance(suite.get("head_branch"), str):
            issues.append(f"check suite {suite['id']}: SHAまたはブランチを確認できない")
            continue
        if suite["head_sha"].lower() != sha.lower() or suite["head_branch"] != _short_ref(ref):
            continue
        result = _gh_wait_suite_runs(target, suite["id"], ref, sha, deadline)
        for run in result.runs:
            candidates.setdefault(run["databaseId"], run)
        issues.extend(result.issues)
        pending_registration.extend(result.pending_registration)
    return RunDiscovery(list(candidates.values()), tuple(dict.fromkeys(issues)), tuple(dict.fromkeys(pending_registration)))


def _waiting_run_list_fn(
    forge: str, repository: str, ref: str, subprocess_timeout: float, *, allow_unpublished: bool = False
) -> WaitRunListFn:
    if forge == "github":
        return functools.partial(
            _gh_wait_runs, repository, ref, timeout=subprocess_timeout, allow_unpublished=allow_unpublished
        )
    return _default_run_list_fn(forge, repository, ref, subprocess_timeout)


def _gh_job_list(repository: str, run: RunRecord, subprocess_timeout: float) -> list[JobRecord]:
    """GitHub Actions runの最新試行ジョブを全ページ取得して正規化する。"""
    run_id = run.get("databaseId")
    if not isinstance(run_id, int) or isinstance(run_id, bool):
        raise RunListError(f"GitHub run databaseId is invalid: {run_id!r}")
    target = _parse_repository(repository)
    if target.project_path.count("/") != 1:
        raise RunListError(Check.MISTAKE.explain(f"GitHub repository指定が不正: {repository!r}"))
    command = [
        "gh",
        "api",
        "-X",
        "GET",
        f"repos/{target.project_path}/actions/runs/{run_id}/jobs?filter=latest&per_page=100",
        "--paginate",
        "--slurp",
    ]
    if target.hostname is not None:
        command.extend(["--hostname", target.hostname])
    payload = _run_forge_json_command(command, subprocess_timeout, "gh api jobs")
    if not isinstance(payload, list) or not all(isinstance(page, dict) for page in payload):
        raise RunListError(f"gh api jobs returned unexpected JSON shape: {payload!r}")
    job_pages = [page.get("jobs") for page in payload]
    if not all(isinstance(page_jobs, list) for page_jobs in job_pages):
        raise RunListError(f"gh api jobs returned unexpected jobs shape: {payload!r}")
    job_payload = [item for page_jobs in job_pages for item in page_jobs]
    if not all(isinstance(item, dict) for item in job_payload):
        raise RunListError(f"gh api jobs returned unexpected job shape: {payload!r}")
    jobs: list[_Job] = []
    for item in job_payload:
        if not isinstance(item.get("id"), int) or isinstance(item.get("id"), bool) or not isinstance(item.get("name"), str):
            raise RunListError(f"gh api jobs returned unexpected job shape: {item!r}")
        status = item.get("status")
        conclusion = item.get("conclusion")
        if not isinstance(status, str) or (conclusion is not None and not isinstance(conclusion, str)):
            raise RunListError(f"gh api jobs returned unexpected job state: {item!r}")
        jobs.append(
            {
                "name": item["name"],
                "status": status,
                "conclusion": conclusion,
                "url": item.get("html_url", ""),
                "checkRunUrl": item.get("check_run_url"),
                "databaseId": item["id"],
                "allowFailure": False,
            }
        )
    return [dict(job) for job in jobs]


# GitLabパイプラインの未完了ステータス。`canceling`は取り消しの進行中のため未完了として待機を継続する。
# 典拠: https://docs.gitlab.com/api/pipelines/ の「List project pipelines」応答仕様。
_GITLAB_PENDING_STATUSES = frozenset(
    {
        "created",
        "waiting_for_resource",
        "preparing",
        "waiting_for_callback",
        "pending",
        "running",
        "canceling",
        "scheduled",
    }
)


# GitLabの単一`status`をGitHubの`conclusion`語彙へ写像する。
# `canceled`（lが1つ）と`cancelled`（lが2つ）の綴り差を吸収しないと、
# 待機側の全cancelled判定（`_all_cancelled`）が成立しない。
# `manual`は手動ジョブ待ちで自動進行しないため、完了かつ非成功として扱う
# （未完了とすると必ずタイムアウトへ至る。GitHubの`action_required`と意味が対応する）。
_GITLAB_STATUS_TO_CONCLUSION = {
    "success": "success",
    "failed": "failure",
    "canceled": "cancelled",
    "skipped": "skipped",
    "manual": "action_required",
}


def _normalize_gitlab_pipeline(pipeline: dict[str, Any]) -> _Pipeline:
    status = str(pipeline.get("status", ""))
    pipeline_id = pipeline.get("id")
    completed = status not in _GITLAB_PENDING_STATUSES
    return {
        "name": pipeline.get("name") or f"pipeline #{pipeline_id}",
        "status": "completed" if completed else "in_progress",
        "conclusion": _GITLAB_STATUS_TO_CONCLUSION.get(status, status) if completed else None,
        "url": pipeline.get("web_url", ""),
        "databaseId": pipeline_id,
        "headSha": pipeline.get("sha", ""),
        "event": pipeline.get("source"),
        "createdAt": pipeline.get("created_at", ""),
    }


def _glab_pipeline_list(repository: str, ref: str, sha: str, subprocess_timeout: float) -> list[RunRecord]:
    env = _glab_environment(repository)
    payload = _run_forge_json_command(
        [
            "glab",
            "ci",
            "list",
            "--repo",
            _forge_cli.glab_repository(repository, environment=env),
            "--ref",
            _short_ref(ref),
            "--sha",
            sha,
            "-F",
            "json",
            "-P",
            "100",
        ],
        subprocess_timeout,
        "glab ci list",
        env=env,
    )
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise RunListError(f"glab ci list returned unexpected JSON shape: {payload!r}")
    return _glab_expand_pipelines(repository, payload, subprocess_timeout)


def _glab_published_pipelines(repository: str, ref: str, sha: str, subprocess_timeout: float) -> list[dict[str, Any]]:
    target = _parse_repository(repository)
    endpoint = (
        f"projects/{quote(target.project_path, safe='')}/pipelines?ref={quote(_short_ref(ref), safe='')}&sha={sha}&per_page=100"
    )
    payload = _run_forge_json_command(
        ["glab", "api", endpoint, "-X", "GET", "--paginate", "--output", "json"],
        subprocess_timeout,
        "glab api pipelines",
        env=_glab_environment(repository),
    )
    if not isinstance(payload, list) or not all(
        isinstance(item, dict)
        and type(item.get("id")) is int
        and item["id"] > 0
        and item.get("sha") == sha
        and item.get("ref") == _short_ref(ref)
        for item in payload
    ):
        raise RunListError("GitLabの実行一覧が不完全か、公開先ref・SHAと異なります")
    return payload


def _glab_named_pipeline(
    sha: str, *, repository: str, ref: str, pipeline_id: int, subprocess_timeout: float
) -> list[RunRecord]:
    payload = _glab_api(repository, f"pipelines/{pipeline_id}", subprocess_timeout, "glab api pipeline")
    if (
        not isinstance(payload, dict)
        or type(payload.get("id")) is not int
        or payload["id"] != pipeline_id
        or type(payload.get("project_id")) is not int
        or payload["project_id"] <= 0
        or payload.get("sha") != sha
        or payload.get("ref") != _short_ref(ref)
        or "tag" in payload
        and payload["tag"] is not ref.startswith("refs/tags/")
    ):
        raise RunListError(f"GitLabの実行 {pipeline_id} を公開先プロジェクト・ref・SHAに対応付けられません")
    return _glab_expand_pipelines(repository, [payload], subprocess_timeout)


def _glab_expand_pipelines(repository: str, payload: list[dict[str, Any]], subprocess_timeout: float) -> list[RunRecord]:
    roots = [_normalize_gitlab_pipeline(item) for item in payload]
    pipelines = list(roots)
    seen_ids = {item.get("databaseId") for item in pipelines}
    for parent, run in zip(payload, roots, strict=True):
        parent_id = parent.get("id")
        parent_project_id = parent.get("project_id")
        if not isinstance(parent_id, int) or isinstance(parent_id, bool):
            raise RunListError(f"glab ci list returned invalid pipeline id: {parent!r}")
        if not isinstance(parent_project_id, int) or isinstance(parent_project_id, bool):
            continue
        children = _glab_downstream_pipelines(repository, parent_id, parent_project_id, subprocess_timeout)
        run["downstreamPipelineIds"] = [child["id"] for child in children]
        for child in children:
            child_id = child.get("id")
            if child_id not in seen_ids:
                pipelines.append(_normalize_gitlab_pipeline(child))
                seen_ids.add(child_id)
    return [dict(run) for run in pipelines]


def _glab_downstream_pipelines(
    repository: str,
    parent_pipeline_id: int,
    parent_project_id: int,
    subprocess_timeout: float,
) -> list[dict[str, Any]]:
    target = _parse_repository(repository)
    encoded_project = quote(target.project_path, safe="")
    children: list[dict[str, Any]] = []
    pending = [parent_pipeline_id]
    visited = {parent_pipeline_id}
    while pending:
        current_id = pending.pop(0)
        command = [
            "glab",
            "api",
            f"projects/{encoded_project}/pipelines/{current_id}/bridges?per_page=100",
            "--paginate",
            "--output",
            "json",
        ]
        bridges = _run_forge_json_command(command, subprocess_timeout, "glab api bridges", env=_glab_environment(repository))
        if not isinstance(bridges, list) or not all(isinstance(item, dict) for item in bridges):
            raise RunListError(f"glab api bridges returned unexpected JSON shape: {bridges!r}")
        for bridge in bridges:
            downstream = bridge.get("downstream_pipeline")
            if downstream is None:
                continue
            if not isinstance(downstream, dict):
                raise RunListError(f"glab api bridges returned invalid downstream pipeline: {bridge!r}")
            if downstream.get("project_id") != parent_project_id:
                continue
            child_id = downstream.get("id")
            if not isinstance(child_id, int) or isinstance(child_id, bool):
                raise RunListError(f"glab api bridges returned invalid downstream pipeline id: {bridge!r}")
            if child_id in visited:
                continue
            visited.add(child_id)
            child_command = [
                "glab",
                "api",
                f"projects/{encoded_project}/pipelines/{child_id}",
                "--output",
                "json",
            ]
            child = _run_forge_json_command(
                child_command, subprocess_timeout, "glab api downstream pipeline", env=_glab_environment(repository)
            )
            if not isinstance(child, dict):
                raise RunListError(f"glab api downstream pipeline returned unexpected JSON shape: {child!r}")
            children.append(child)
            pending.append(child_id)
    return children


def _glab_job_list(repository: str, run: RunRecord, subprocess_timeout: float) -> list[JobRecord]:
    pipeline_id = run.get("databaseId")
    if not isinstance(pipeline_id, int) or isinstance(pipeline_id, bool):
        raise RunListError(f"GitLab pipeline databaseId is invalid: {pipeline_id!r}")
    target = _parse_repository(repository)
    encoded_project = quote(target.project_path, safe="")
    command = [
        "glab",
        "api",
        f"projects/{encoded_project}/pipelines/{pipeline_id}/jobs?include_retried=false&per_page=100",
        "--paginate",
        "--output",
        "json",
    ]
    payload = _run_forge_json_command(command, subprocess_timeout, "glab api jobs", env=_glab_environment(repository))
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise RunListError(f"glab api jobs returned unexpected JSON shape: {payload!r}")
    jobs: list[_Job] = []
    for item in payload:
        allow_failure = item.get("allow_failure")
        if not isinstance(allow_failure, bool):
            raise RunListError(f"glab api jobs returned invalid allow_failure: {item!r}")
        if not isinstance(item.get("id"), int) or isinstance(item.get("id"), bool) or not isinstance(item.get("name"), str):
            raise RunListError(f"glab api jobs returned unexpected job shape: {item!r}")
        status = item.get("status")
        if not isinstance(status, str):
            raise RunListError(f"glab api jobs returned unexpected job state: {item!r}")
        normalized_status = "cancelled" if status == "canceled" else status
        jobs.append(
            {
                "name": item["name"],
                "status": normalized_status,
                "conclusion": "failure" if status == "failed" else normalized_status,
                "url": item.get("web_url", ""),
                "databaseId": item["id"],
                "allowFailure": allow_failure,
            }
        )
    return [dict(job) for job in jobs]


def _run_forge_json_command(
    command: list[str], subprocess_timeout: float, description: str, *, env: dict[str, str] | None = None
) -> Any:
    """外部CLIのJSON応答をUTF-8で厳格にデコードし、取得エラーを`RunListError`へ統合する。"""

    def error_factory(failure: _json_command.Failure) -> Exception:
        if failure.kind == "timeout":
            return RunListError(f"{description} timed out after {subprocess_timeout:.0f}s")
        if failure.kind == "not-found":
            return RunListError(f"{command[0]} command not found")
        if failure.kind == "decode":
            return RunListError(f"{description} returned non-UTF-8 output: {failure.detail}")
        if failure.kind == "exit":
            kind = (
                GitLabNotFound
                if command[0] == "glab"
                and re.search(r"\b(?:HTTP\s+404\b|404\s+(?:[a-z]+\s+)?Not Found\b)", failure.stderr, re.IGNORECASE)
                else RunListError
            )
            return kind(f"{description} failed (exit={failure.returncode}): {failure.stderr.strip()}")
        return RunListError(f"{description} returned invalid JSON: {failure.detail}")

    return _json_command.run(command, subprocess_timeout, error_factory=error_factory, env=env, retry_read=True)


def _github_ci_configured(repository: str, sha: str, subprocess_timeout: float) -> bool | None:
    """GitHub tree応答からCI workflowの有無を確定する。

    判定不能な応答はCI定義不在と確定せず、呼び出し元が既存のrun登録猶予へ後退できるように`None`を返す。
    """
    try:
        target = _parse_repository(repository)
        if target.project_path.count("/") != 1:
            return None
        command = [
            "gh",
            "api",
            "-X",
            "GET",
            f"repos/{target.project_path}/git/trees/{sha}?recursive=1",
        ]
        if target.hostname is not None:
            command.extend(["--hostname", target.hostname])
        payload = _run_forge_json_command(command, subprocess_timeout, "gh api git tree")
    except RunListError:
        return None
    if not isinstance(payload, dict) or payload.get("truncated") is not False:
        return None
    tree = payload.get("tree")
    if not isinstance(tree, list):
        return None
    for item in tree:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        if not isinstance(path, str):
            continue
        workflow_path = pathlib.PurePosixPath(path)
        if (
            item.get("type") == "blob"
            and workflow_path.parent == pathlib.PurePosixPath(".github/workflows")
            and workflow_path.suffix in {".yml", ".yaml"}
        ):
            return True
    return False


def _gitlab_ci_lint(
    repository: str, sha: str, ref: str, subprocess_timeout: float, *, dry_run: bool = True
) -> dict[str, Any] | None:
    try:
        target = _parse_repository(repository)
        # GETのcontent_refで対象commitの設定を読み、dry_run_refでpush先の文脈を指定する。
        # API仕様: https://docs.gitlab.com/api/lint/#validate-existing-cicd-configuration
        endpoint = (
            f"projects/{quote(target.project_path, safe='')}/ci/lint?content_ref={quote(sha, safe='')}"
            f"&dry_run={str(dry_run).lower()}&dry_run_ref={quote(_short_ref(ref), safe='')}&include_jobs=true"
        )
        payload = _run_forge_json_command(
            ["glab", "api", endpoint, "-X", "GET", "--output", "json"],
            subprocess_timeout,
            "glab api ci lint",
            env=_glab_environment(repository),
        )
    except RunListError:
        return None
    return payload if isinstance(payload, dict) else None


def _gitlab_ci_exclusion(
    repository: str, sha: str, ref: str, subprocess_timeout: float, *, include_missing_config: bool = False
) -> list[str] | None:
    """CI Lintで確定した非生成理由を返す。判定不能なら既存の登録待機へ進める。"""
    payload = _gitlab_ci_lint(repository, sha, ref, subprocess_timeout)
    if payload is None or payload.get("valid") is not False:
        return None
    jobs = payload.get("jobs")
    errors = payload.get("errors")
    if not isinstance(jobs, list) or jobs or not isinstance(errors, list) or not errors:
        return None
    # 設定誤りを非生成へ誤分類すると失敗CIを見逃すため、確認済みの完全一致だけを受理する。
    non_generation = {"The pipeline did not run. Review the workflow:rules configuration for the pipeline."}
    if include_missing_config and errors == ["Missing CI config file"]:
        return errors
    if not all(isinstance(error, str) and error in non_generation for error in errors):
        return None
    return errors


def _resolve_forge(explicit: str, repository: str, cwd: pathlib.Path | None = None) -> tuple[str, str]:
    if explicit != "auto":
        return explicit, repository
    target = _parse_repository(repository)
    if target.hostname is not None:
        if forge := _forge_from_hostname(target.hostname):
            return forge, repository
        raise RunListError("指定ホストのforge種別を判別できない")

    try:
        registered = config_settings.repository_settings(check_paths=False)
    except (OSError, ValueError) as exc:
        raise RunListError(f"リポジトリ登録を読み取れない: {exc}") from exc
    hostnames = _remote_hostnames(target.project_path, cwd)
    for key in registered:
        try:
            registered_target = _parse_repository(key)
        except RunListError:
            continue
        if registered_target.hostname is not None and registered_target.project_path.lower() == target.project_path.lower():
            hostnames.append(registered_target.hostname)
    hosts = {host.lower() for host in hostnames}
    if len(hosts) > 1:
        raise RunListError(Check.MISTAKE.explain(f"同じプロジェクトパスに複数のホストが一致: {', '.join(sorted(hosts))}"))
    if hosts:
        host = hosts.pop()
        if forge := _forge_from_hostname(host):
            if "." not in host or (forge == "github" and target.project_path.count("/") != 1):
                raise RunListError("自動判定したホストとプロジェクトパスをCI照会用の識別子に変換できない")
            # Gitの転送方式やSSHポートはAPIの接続設定に引き継がない。  # pyfltr: allow-comment
            return forge, f"{host}/{target.project_path}"
    raise RunListError("一致するGit remoteとリポジトリ登録から対象forgeを判別できない")


def _forge_from_hostname(hostname: str) -> str | None:
    """ホスト名のラベルから`github`・`gitlab`を判別する。"""
    labels = hostname.lower().split(".")
    if "github" in labels:
        return "github"
    if "gitlab" in labels:
        return "gitlab"
    return None


def _remote_hostnames(project_path: str, cwd: pathlib.Path | None) -> list[str]:
    hostnames: list[str] = []
    for url in _git_remote.remote_urls(cwd, timeout=30):
        try:
            remote = _parse_repository(url)
        except RunListError:
            continue
        if remote.hostname is not None and remote.project_path.lower() == project_path.lower():
            hostnames.append(remote.hostname)
    return hostnames


def _default_run_list_fn(
    forge: str,
    repository: str,
    ref: str,
    subprocess_timeout: float,
) -> RunListFn:
    fetcher = _glab_pipeline_list if forge == "gitlab" else _gh_run_list
    return functools.partial(fetcher, repository, ref, subprocess_timeout=subprocess_timeout)


def _resolve_sha(revision: str, subprocess_timeout: float) -> str | None:
    """`git rev-parse`でrevisionを完全形式のcommit shaへ再帰的にpeelする。

    明示指定されたSHAを同じ処理で完全形式へ変換することで、
    短縮形式を受理しないforge CLIとの扱いを揃える。
    解決失敗時は`None`を返し、呼び出し元で識別子解決失敗として区別できるようにする。
    """
    try:
        result = _git_command.run(
            ["rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=subprocess_timeout,
        )
    except FileNotFoundError, subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _full_ref(ref: str) -> str:
    return ref if ref.startswith("refs/") else f"refs/heads/{ref}"


def _follow_target(forge: str, repository: str, ref: str, base_sha: str, subprocess_timeout: float) -> FollowTarget:
    """push先のブランチの先端を照会し、取り消されたrunの対象SHAとの関係と後続commitを返す。

    後続のrunはpush先で起きるため、手元のrefではなくpush先の先端を起点にする。
    PRのマージのように他の主体がpush先で作ったcommitも、手元へfetchせずに後続として扱える。
    照会の失敗は`RunListError`で返し、呼び出し元の連続失敗の判定に任せる。  pyfltr: allow-comment
    """
    fetcher = _glab_follow_target if forge == "gitlab" else _gh_follow_target
    return fetcher(repository, _full_ref(ref), base_sha, subprocess_timeout)


def _relation(base_sha: str, tip: str | None, is_ancestor: bool, commits: list[str]) -> FollowTarget:
    if tip is None or not is_ancestor:
        return FollowTarget("diverged")
    if tip == base_sha:
        return FollowTarget("same")
    return FollowTarget("descendant", tuple(dict.fromkeys([*commits, tip])))


def _gh_follow_target(repository: str, ref: str, base_sha: str, subprocess_timeout: float) -> FollowTarget:
    target = _parse_repository(repository)
    deadline = time.monotonic() + subprocess_timeout
    matching = _gh_wait_api(target, f"git/matching-refs/{quote(ref.removeprefix('refs/'), safe='/')}", deadline)
    if not isinstance(matching, list):
        raise RunListError(f"git/matching-refs: 想定外の応答: {matching!r}")
    tips = [
        item["object"].get("sha")
        for item in matching
        if isinstance(item, dict) and item.get("ref") == ref and isinstance(item.get("object"), dict)
    ]
    if not tips:
        return _relation(base_sha, None, False, [])
    tip = tips[0]
    if not isinstance(tip, str):
        raise RunListError(f"git/matching-refs: 先端のSHAを確認できない: {matching!r}")
    if tip == base_sha:
        return _relation(base_sha, tip, True, [])
    pages = _gh_wait_api(target, f"compare/{base_sha}...{tip}", deadline, paginate=True)
    if not isinstance(pages, list) or not pages or not all(isinstance(page, dict) for page in pages):
        raise RunListError(f"compare: 想定外の応答: {pages!r}")
    status = pages[0].get("status")
    if status not in {"ahead", "identical", "behind", "diverged"}:
        raise RunListError(f"compare: 祖先関係を確認できない: status={status!r}")
    commits = [
        commit["sha"]
        for page in pages
        for commit in page.get("commits") or []
        if isinstance(commit, dict) and isinstance(commit.get("sha"), str)
    ]
    return _relation(base_sha, tip, status in {"ahead", "identical"}, commits)


def _glab_api(repository: str, endpoint: str, subprocess_timeout: float, description: str) -> Any:
    target = _parse_repository(repository)
    return _run_forge_json_command(
        ["glab", "api", f"projects/{quote(target.project_path, safe='')}/{endpoint}", "-X", "GET", "--output", "json"],
        subprocess_timeout,
        description,
        env=_glab_environment(repository),
    )


def _glab_follow_target(repository: str, ref: str, base_sha: str, subprocess_timeout: float) -> FollowTarget:
    if not ref.startswith("refs/heads/"):
        raise RunListError(Check.MISTAKE.explain(f"GitLabの後続commitの照会はブランチだけに対応する: {ref}"))
    branch = ref.removeprefix("refs/heads/")
    branches = _glab_api(
        repository,
        f"repository/branches?search={quote(f'^{branch}$', safe='')}",
        subprocess_timeout,
        "glab api repository branches",
    )
    if not isinstance(branches, list):
        raise RunListError(f"glab api repository branches: 想定外の応答: {branches!r}")
    tips = [
        item["commit"].get("id")
        for item in branches
        if isinstance(item, dict) and item.get("name") == branch and isinstance(item.get("commit"), dict)
    ]
    if not tips:
        return _relation(base_sha, None, False, [])
    tip = tips[0]
    if not isinstance(tip, str):
        raise RunListError(f"glab api repository branches: 先端のSHAを確認できない: {branches!r}")
    if tip == base_sha:
        return _relation(base_sha, tip, True, [])
    query = f"refs%5B%5D={quote(base_sha, safe='')}&refs%5B%5D={quote(tip, safe='')}"
    merge_base = _glab_api(repository, f"repository/merge_base?{query}", subprocess_timeout, "glab api merge_base")
    if not isinstance(merge_base, dict) or not isinstance(merge_base.get("id"), str):
        raise RunListError(f"glab api merge_base: 想定外の応答: {merge_base!r}")
    if merge_base["id"] != base_sha:
        return _relation(base_sha, tip, False, [])
    compare = _glab_api(
        repository,
        f"repository/compare?from={quote(base_sha, safe='')}&to={quote(tip, safe='')}",
        subprocess_timeout,
        "glab api repository compare",
    )
    if not isinstance(compare, dict) or not isinstance(compare.get("commits"), list):
        raise RunListError(f"glab api repository compare: 想定外の応答: {compare!r}")
    commits = [item["id"] for item in compare["commits"] if isinstance(item, dict) and isinstance(item.get("id"), str)]
    return _relation(base_sha, tip, True, commits)
