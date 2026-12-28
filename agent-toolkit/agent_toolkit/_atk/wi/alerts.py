"""GitHubの`schedule`は既定ブランチでだけ動くため、ほかのブランチを監視する時も読む。
GitLabの脆弱性アラート（Dependency Scanningなど）はGitLab Ultimateプラン限定機能のため対象外とする。
pyfltr: allow-comment(外部制約)
"""

from __future__ import annotations

import dataclasses
import datetime
import functools
import json
import pathlib
import re
import subprocess
import time
import urllib.parse
from collections.abc import Callable, Collection, Iterator
from typing import Any

from agent_toolkit._atk import commit_ci, wait_ci_forge
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import wait_ci_failed_tests as _wait_ci_failed_tests
from agent_toolkit._atk.wi import add as _add
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filters
from agent_toolkit._atk.wi.constants import WI_STATES, WI_TYPE_AWI
from agent_toolkit._atk.wi.entry_text import EntryText, parse_frontmatter
from agent_toolkit._atk.wi.formatters import parse_alert_keys
from agent_toolkit._common import display_time as _display_time
from agent_toolkit._common import json_command as _json_command
from agent_toolkit._common import network_retry, wi_archive
from agent_toolkit._common import process_tree as _process_tree
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt, diagnostic_line_excerpt, redact_secrets
from agent_toolkit._git import command as _git_command
from agent_toolkit._git import forge_cli as _forge_cli
from agent_toolkit._git import refs as _git_refs
from agent_toolkit._git import remote as _git_remote

GH_SUBPROCESS_TIMEOUT = 30.0
_GLAB_SUBPROCESS_TIMEOUT = 30.0
_GIT_SUBPROCESS_TIMEOUT = 10.0
_PROMOTION_DAYS = 7
_API_PAGE = 100
_DIAGNOSTIC_JOBS = 3
_DIAGNOSTIC_ERROR_LINES = 10
_DIAGNOSTIC_TAIL_LINES = 20
_DIAGNOSTIC_LINE_CHARS = 300
_ERROR_LINE = re.compile(r"##\[error\]|error|fail|traceback|exception", re.IGNORECASE)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

GhRunListFn = Callable[[str, str | None], list[dict]]
GlabCiListFn = Callable[[str, str], list[dict]]
GlabApiFn = Callable[[str, str], Any]
GitCaptureFn = Callable[[pathlib.Path, list[str]], str | None]
HeadFn = Callable[[str, str], str]


ALERT_FAILURE_NEXT_ACTION = (
    "対応不要（待機は継続しました）。繰り返す場合は`gh auth status`（GitLabは`glab auth status`）で認証を確認してください"
)


_CLOSING = (
    "後続の実行の成功だけを理由に閉じない。原因を直したコミットがあれば、それを記録して閉じてよく、追加の変更を要しない。"
    "コミットを示せなければ、保存された証拠から原因を決め、"
    "`agent-basics:bugfix/references/prevention-and-ci.md`の「試験の成否が揺れた時の扱い」"
    "（試験以外の失敗は「再実行と広域の障害」）に従う。"
)


class AlertCollectError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Alert:
    keys: tuple[str, ...]
    title: str
    body: str
    completion: str
    diagnostics: Callable[[], str] | None = None
    target_branch: str | None = None

    def details(self) -> str:
        return f"{self.body}\n\n{self.diagnostics()}" if self.diagnostics else self.body


@dataclasses.dataclass(frozen=True)
class AlertCheckResult:
    submitted: int
    failures: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class RunContext:
    created_at: str
    sha: str
    head_sha: str | None
    head_error: str | None

    def description(self) -> str:
        comparison = "一致" if self.sha == self.head_sha else "不一致"
        head = self.head_sha or f"取得不能（{self.head_error}）"
        if self.head_sha is None or not self.sha:
            comparison = "判定不能"
        return (
            f"- 実行作成日時: {self.created_at or '応答に作成日時が無い'}\n"
            f"- 対象コミット: {self.sha or '応答にSHAが無い'}\n"
            f"- 収集時点のブランチHEAD: {head}\n"
            f"- HEADとの比較: {comparison}\n"
        )

    def investigation(self) -> str:
        if self.head_sha is not None and self.sha == self.head_sha:
            return ""
        return (
            "ブランチHEADで実行が作成されない理由（CI定義の有無と起動条件）を確認し、"
            "失敗の原因がブランチHEADに残るか判定する。原因が残らない場合は、原因をなくしたコミットを記録して完了とし、"
            "追加の変更や後続の実行を要しない。"
        )


def _failed(record: dict) -> bool:
    return commit_ci.conclusion_state(record.get("conclusion")) is commit_ci.State.FAILURE


def _pipeline_state(pipeline: dict) -> commit_ci.State:
    return commit_ci.run_state(dict(wait_ci_forge.normalize_gitlab_pipeline(pipeline)))


def _run_context(created_at: str, sha: str, repo: str, branch: str, head_fn: HeadFn) -> RunContext:
    try:
        return RunContext(created_at, sha, head_fn(repo, branch), None)
    except AlertCollectError as exc:
        return RunContext(created_at, sha, None, str(exc))


def _branch_head(payload: Any, sha_field: str) -> str:
    commit = payload.get("commit") if isinstance(payload, dict) else None
    sha = commit.get(sha_field) if isinstance(commit, dict) else None
    if not isinstance(sha, str) or not sha:
        raise AlertCollectError("ブランチ応答にコミットのSHAが無い")
    return sha


def _github_head(repo: str, branch: str) -> str:
    target = _git_remote.parse_remote_location(repo)
    command = ["gh", "api", f"repos/{target.project_path}/branches/{urllib.parse.quote(branch, safe='')}"]
    if target.hostname:
        command.extend(("--hostname", target.hostname))
    payload = run_alert_json_command(command, timeout=GH_SUBPROCESS_TIMEOUT, operation="GitHubブランチHEAD", expected_type=dict)
    return _branch_head(payload, "sha")


def _gitlab_head(repo: str, branch: str) -> str:
    target = _git_remote.parse_remote_location(repo)
    endpoint = (
        f"projects/{urllib.parse.quote(target.project_path, safe='')}/repository/branches/{urllib.parse.quote(branch, safe='')}"
    )
    return _branch_head(_run_glab_api(repo, endpoint), "id")


def _now_display() -> str:
    return _display_time.format_display_time(datetime.datetime.now().astimezone())


def _run_git_capture(local_path: pathlib.Path, args: list[str]) -> str | None:
    output = _git_command.query(args, local_path, absent=(1, 128), timeout=_GIT_SUBPROCESS_TIMEOUT)
    return None if output is None else output.strip()


def resolve_target_branch(local_path: pathlib.Path, *, git_fn: GitCaptureFn = _run_git_capture) -> str | None:
    resolved = _git_refs.resolve_branch(local_path, git_fn=git_fn, upstream=True)
    return resolved.branch if resolved else None


def run_alert_json_command(
    command: list[str],
    *,
    timeout: float,
    operation: str,
    expected_type: type | tuple[type, ...] = list,
    env: dict[str, str] | None = None,
) -> Any:

    def error_factory(failure: _json_command.Failure) -> Exception:
        if failure.kind == "timeout":
            return AlertCollectError(f"{operation}がタイムアウトしました")
        if failure.kind == "not-found":
            return AlertCollectError(f"{command[0]}コマンドが見つかりません")
        if failure.kind == "decode":
            return AlertCollectError(f"{operation}の標準出力をUTF-8としてデコードできません: {failure.detail}")
        if failure.kind == "exit":
            return AlertCollectError(f"{operation}が失敗しました（exit={failure.returncode}）: {failure.stderr.strip()}")
        return AlertCollectError(f"{operation}の応答をJSONとして解析できません: {failure.detail}")

    payload = _json_command.run(command, timeout, error_factory=error_factory, strict_stderr=False, env=env, retry_read=True)
    if not isinstance(payload, expected_type):
        excerpt = diagnostic_excerpt(json.dumps(payload, ensure_ascii=False), prefix_chars=200)
        raise AlertCollectError(f"{operation}の応答形状が不正です: {excerpt!r}")
    return payload


def _run_alert_text_command(command: list[str], *, timeout: float, operation: str, env: dict[str, str] | None = None) -> str:
    try:
        result = network_retry.retry_result(
            lambda remaining: _process_tree.run_with_timeout(
                command, capture_output=True, check=False, timeout=remaining, env=env
            ),
            deadline=time.monotonic() + timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise AlertCollectError(f"{operation}がタイムアウトしました") from exc
    except FileNotFoundError as exc:
        raise AlertCollectError(f"{command[0]}コマンドが見つかりません") from exc
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="backslashreplace").strip()
        raise AlertCollectError(f"{operation}が失敗しました（exit={result.returncode}）: {stderr}")
    return result.stdout.decode("utf-8", errors="replace")


def _log_excerpt(text: str) -> str:
    """末尾だけでは、後処理の出力が続いた回に失敗した検査の行が失われるため、失敗を示す行を別に残す。
    pyfltr: allow-comment(判断の理由)
    """

    def select(lines: list[str]) -> list[int | str]:
        tail_start = max(0, len(lines) - _DIAGNOSTIC_TAIL_LINES)
        errors = [index for index in range(tail_start) if _ERROR_LINE.search(lines[index])][-_DIAGNOSTIC_ERROR_LINES:]
        return [*errors, *(["…"] if errors else []), *range(tail_start, len(lines))]

    safe = diagnostic_line_excerpt(_ANSI_ESCAPE.sub("", text), line_chars=_DIAGNOSTIC_LINE_CHARS, select=select)
    return "\n".join("        " + line for line in safe)


def _diagnostics_section(jobs: list[tuple[str, str, Callable[[], str]]]) -> str:
    parts = ["### 失敗の診断（検知時に取得）\n"]
    for name, summary, fetch_log in jobs[:_DIAGNOSTIC_JOBS]:
        try:
            excerpt = _log_excerpt(fetch_log())
        except AlertCollectError as exc:
            excerpt = f"        ログを取得できなかった: {redact_secrets(str(exc))}"
        parts.append(f"- job `{name}`（{summary}）\n\n{excerpt}\n")
    if len(jobs) > _DIAGNOSTIC_JOBS:
        parts.append(f"- ほか{len(jobs) - _DIAGNOSTIC_JOBS}件の失敗ジョブは上記の取得手順で確認する。\n")
    if not jobs:
        parts.append("失敗したジョブを特定できなかった。上記の取得手順で確認する。\n")
    return "\n".join(parts)


def _unavailable_diagnostics(exc: Exception) -> str:
    return f"### 失敗の診断（検知時に取得）\n\n失敗の診断を取得できなかった: {redact_secrets(str(exc))}\n"


def _github_failure_diagnostics(repo: str, run_id: str) -> str:
    try:
        payload = run_alert_json_command(
            ["gh", "run", "view", run_id, "--repo", repo, "--json", "jobs"],
            timeout=GH_SUBPROCESS_TIMEOUT,
            operation=f"gh run view {run_id}",
            expected_type=dict,
        )
        failed = [
            job
            for job in payload.get("jobs") or []
            if isinstance(job, dict) and _failed(job) and job.get("databaseId") is not None
        ]
    except AlertCollectError as exc:
        return _unavailable_diagnostics(exc)

    def job_entry(job: dict) -> tuple[str, str, Callable[[], str]]:
        steps = [str(step.get("name")) for step in job.get("steps") or [] if _failed(step)]
        summary = f"{job.get('conclusion')}。失敗したステップ: {', '.join(steps) or '不明'}"
        command = list(_forge_cli.failure_log_commands("github", repo, str(job["databaseId"]), job=True)[0])
        return (
            str(job.get("name")),
            summary,
            lambda: _run_alert_text_command(
                command, timeout=_wait_ci_failed_tests.JOB_LOG_TIMEOUT, operation="gh api（ジョブログ）"
            ),
        )

    return _diagnostics_section([job_entry(job) for job in failed])


def _gitlab_failure_diagnostics(repo: str, pipeline_id: str) -> str:
    try:
        payload = run_alert_json_command(
            [
                *("glab", "ci", "get", "--repo", _forge_cli.glab_repository(repo, prefer_environment=True)),
                *("-p", pipeline_id, "-d", "--status=failed", "-F", "json"),
            ],
            timeout=_GLAB_SUBPROCESS_TIMEOUT,
            operation=f"glab ci get {pipeline_id}",
            expected_type=dict,
            env=_forge_cli.glab_environment(repo, prefer_environment=True),
        )
        failed = [job for job in payload.get("jobs") or [] if isinstance(job, dict) and job.get("id") is not None]
    except AlertCollectError as exc:
        return _unavailable_diagnostics(exc)
    return _gitlab_job_diagnostics(repo, failed)


def _gitlab_job_diagnostics(repo: str, jobs: list[dict]) -> str:
    glab_repo = _forge_cli.glab_repository(repo, prefer_environment=True)
    env = _forge_cli.glab_environment(repo, prefer_environment=True)

    def job_entry(job: dict) -> tuple[str, str, Callable[[], str]]:
        summary = f"stage {job.get('stage')}、{job.get('status')}。失敗理由: {job.get('failure_reason') or '不明'}"
        command = ["glab", "ci", "trace", str(job["id"]), "--repo", glab_repo]
        return (
            str(job.get("name")),
            summary,
            lambda: _run_alert_text_command(command, timeout=_GLAB_SUBPROCESS_TIMEOUT, operation="glab ci trace", env=env),
        )

    return _diagnostics_section([job_entry(job) for job in jobs])


def _run_gh_run_list(repo: str, branch: str | None) -> list[dict]:
    return run_alert_json_command(
        [
            "gh",
            "run",
            "list",
            "--repo",
            repo,
            *(("--event", "schedule") if branch is None else ("--branch", branch)),
            "--limit",
            "20",
            "--json",
            "databaseId,workflowName,status,conclusion,headBranch,headSha,url,createdAt,event",
        ],
        timeout=GH_SUBPROCESS_TIMEOUT,
        operation=f"gh run list（{repo}）",
    )


def collect_github_ci_failures(
    repo: str, branch: str, *, run_list_fn: GhRunListFn = _run_gh_run_list, head_fn: HeadFn | None = None
) -> list[Alert]:
    return _github_run_alerts(repo, [(branch, run) for run in run_list_fn(repo, branch)], head_fn or _github_head)


def collect_github_schedule_failures(
    repo: str, monitored: Collection[str], *, run_list_fn: GhRunListFn = _run_gh_run_list, head_fn: HeadFn | None = None
) -> list[Alert]:
    runs = [
        (ref, run)
        for run in run_list_fn(repo, None)
        if run.get("event") == "schedule" and isinstance(ref := run.get("headBranch"), str) and ref and ref not in monitored
    ]
    return _github_run_alerts(repo, runs, head_fn or _github_head)


def _github_run_alerts(repo: str, runs: list[tuple[str, dict]], head_fn: HeadFn) -> list[Alert]:
    latest_by_trigger: dict[tuple[str, object], tuple[str, dict]] = {}
    for branch, run in runs:
        name = run.get("workflowName")
        if not isinstance(name, str):
            continue
        trigger = (name, run.get("event"))
        if trigger in latest_by_trigger or commit_ci.run_state(run) not in commit_ci.CONCLUSIVE:
            continue
        latest_by_trigger[trigger] = (branch, run)
    alerts: list[Alert] = []
    context_by_branch: dict[str, RunContext] = {}
    for (name, _event), (branch, run) in latest_by_trigger.items():
        if not _failed(run):
            continue
        run_id = run.get("databaseId")
        if run_id is None:
            continue
        if branch not in context_by_branch:
            context_by_branch[branch] = _run_context("", "", repo, branch, head_fn)
        head = context_by_branch[branch]
        context = dataclasses.replace(head, created_at=str(run.get("createdAt", "")), sha=str(run.get("headSha", "")))
        body = (
            f"ワークフロー`{name}`がブランチ`{branch}`で失敗している。\n\n"
            f"- 実行URL: {run.get('url', '')}\n"
            f"- 起動契機: {run.get('event') or '応答に起動契機が無い'}\n"
            f"{context.description()}"
            f"- 検知日時: {_now_display()}\n\n"
            f"{_forge_cli.failure_next_action('github', repo, str(run_id))}。\n"
            f"{context.investigation()}"
        )
        completion = (
            f"対象ワークフロー`{name}`の失敗の原因が決まり、ブランチ`{branch}`でそのワークフローが成功する。"
            f"{_CLOSING}{context.investigation()}"
        )
        alerts.append(
            Alert(
                keys=(f"github-run:{run_id}",),
                title=f"ワークフロー{name}失敗",
                body=body,
                completion=completion,
                diagnostics=functools.partial(_github_failure_diagnostics, repo, str(run_id)),
            )
        )
    return alerts


def _run_glab_ci_list(repo: str, ref: str) -> list[dict]:
    return run_alert_json_command(
        [
            "glab",
            "ci",
            "list",
            "-R",
            _forge_cli.glab_repository(repo, prefer_environment=True),
            "--ref",
            ref,
            "-F",
            "json",
            "--per-page",
            "5",
        ],
        timeout=_GLAB_SUBPROCESS_TIMEOUT,
        operation=f"glab ci list（{repo}）",
        env=_forge_cli.glab_environment(repo, prefer_environment=True),
    )


def collect_gitlab_ci_failures(
    repo: str, branch: str, *, ci_list_fn: GlabCiListFn = _run_glab_ci_list, head_fn: HeadFn | None = None
) -> list[Alert]:
    pipelines = commit_ci.related(ci_list_fn(repo, branch), "gitlab", key="source")
    pipeline = next((item for item in pipelines if _pipeline_state(item) in commit_ci.CONCLUSIVE), None)
    if pipeline is None or _pipeline_state(pipeline) is not commit_ci.State.FAILURE or pipeline.get("id") is None:
        return []
    context = _run_context(
        str(pipeline.get("created_at", "")), str(pipeline.get("sha", "")), repo, branch, head_fn or _gitlab_head
    )
    return [_gitlab_pipeline_alert(pipeline, repo, branch, context=context)]


def _gitlab_pipeline_alert(pipeline: dict, repo: str, ref: str, *, context: RunContext, origin: str = "") -> Alert:
    pipeline_id = pipeline["id"]
    body = (
        f"{origin}パイプライン`{pipeline_id}`がブランチ`{ref}`で失敗している。\n\n"
        f"- 実行URL: {pipeline.get('web_url', '')}\n"
        f"- 起動契機: {pipeline.get('source') or '応答に起動契機が無い'}\n"
        f"{context.description()}"
        f"- 検知日時: {_now_display()}\n\n"
        f"{_forge_cli.failure_next_action('gitlab', repo, str(pipeline_id), prefer_environment=True)}。\n"
        f"{context.investigation()}"
    )
    completion = (
        f"対象パイプライン`{pipeline_id}`の失敗の原因が決まり、ブランチ`{ref}`で後続のパイプラインが成功する。"
        f"{_CLOSING}{context.investigation()}"
    )
    return Alert(
        keys=(f"gitlab-pipeline:{pipeline_id}",),
        title=f"パイプライン{pipeline_id}失敗",
        body=body,
        completion=completion,
        diagnostics=functools.partial(_gitlab_failure_diagnostics, repo, str(pipeline_id)),
    )


def _run_glab_api(host: str, endpoint: str) -> Any:
    target: str | _git_remote.RemoteLocation = host
    if "/" not in host:
        parsed = urllib.parse.urlsplit(f"//{host}")
        target = _git_remote.RemoteLocation(parsed.hostname, "", parsed.port)
    return run_alert_json_command(
        ["glab", "api", endpoint],
        timeout=_GLAB_SUBPROCESS_TIMEOUT,
        operation=f"glab api {endpoint}",
        expected_type=(list, dict),
        env=_forge_cli.glab_environment(target, prefer_environment=True),
    )


def collect_gitlab_schedule_failures(
    host: str, repo: str, *, api_fn: GlabApiFn = _run_glab_api, repository_url: str | None = None
) -> list[Alert]:
    """スケジュールの一覧は`last_pipeline`を持たないため、有効なスケジュールごとに個別の取得で直近のパイプラインを得る。
    pyfltr: allow-comment(外部制約)
    """
    project = f"projects/{urllib.parse.quote(repo, safe='')}/pipeline_schedules"
    api_target = repository_url or host
    repository = repository_url or f"{host}/{repo}"
    schedules = api_fn(api_target, f"{project}?per_page=100")
    if not isinstance(schedules, list):
        raise AlertCollectError(
            "Pipeline Scheduleの一覧の応答形状が不正です: "
            f"{diagnostic_excerpt(json.dumps(schedules, ensure_ascii=False), prefix_chars=200)!r}"
        )
    alerts: list[Alert] = []
    heads: dict[str, tuple[str | None, str | None]] = {}
    for schedule in schedules:
        if not isinstance(schedule, dict) or schedule.get("active") is not True or schedule.get("id") is None:
            continue
        detail = api_fn(api_target, f"{project}/{schedule['id']}")
        pipeline = detail.get("last_pipeline") if isinstance(detail, dict) else None
        if not isinstance(pipeline, dict) or pipeline.get("id") is None:
            continue
        if _pipeline_state(pipeline) is not commit_ci.State.FAILURE:
            continue
        ref = str(pipeline.get("ref") or schedule.get("ref") or "")
        description = schedule.get("description") or schedule["id"]
        if ref not in heads:
            endpoint = f"projects/{urllib.parse.quote(repo, safe='')}/repository/branches/{urllib.parse.quote(ref, safe='')}"
            try:
                heads[ref] = (_branch_head(api_fn(api_target, endpoint), "id"), None)
            except AlertCollectError as exc:
                heads[ref] = (None, str(exc))
        head_sha, head_error = heads[ref]
        context = RunContext(str(pipeline.get("created_at", "")), str(pipeline.get("sha", "")), head_sha, head_error)
        alerts.append(
            _gitlab_pipeline_alert(
                pipeline,
                repository,
                ref,
                context=context,
                origin=f"定期実行`{description}`（Pipeline Schedule {schedule['id']}）の",
            )
        )
    return alerts


def _gitlab_list(api_fn: GlabApiFn, api_target: str, endpoint: str) -> list[dict]:
    items: list[dict] = []
    page = 1
    while True:
        payload = api_fn(api_target, f"{endpoint}{'&' if '?' in endpoint else '?'}per_page={_API_PAGE}&page={page}")
        if not isinstance(payload, list):
            excerpt = diagnostic_excerpt(json.dumps(payload, ensure_ascii=False), prefix_chars=200)
            raise AlertCollectError(f"{endpoint}の一覧の応答形状が不正です: {excerpt!r}")
        items.extend(item for item in payload if isinstance(item, dict))
        if len(payload) < _API_PAGE:
            return items
        page += 1


def collect_gitlab_promotion_failures(
    host: str,
    repo: str,
    *,
    now: datetime.datetime,
    branches: tuple[str, ...] = (),
    api_fn: GlabApiFn = _run_glab_api,
    repository_url: str | None = None,
) -> list[Alert]:
    """GitLabは`allow_failure`のジョブだけが失敗したパイプラインを`success`にするため、パイプラインの状態は条件
    にしない。 pyfltr: allow-comment(外部制約)
    """
    project = f"projects/{urllib.parse.quote(repo, safe='')}"
    api_target = repository_url or host
    repository = repository_url or f"{host}/{repo}"
    names = [str(item["name"]) for item in _gitlab_list(api_fn, api_target, f"{project}/protected_branches") if "name" in item]
    if not names:
        return []
    protected = re.compile("|".join(re.escape(name).replace(r"\*", ".*") for name in names))
    since = now.astimezone(datetime.UTC) - datetime.timedelta(days=_PROMOTION_DAYS)
    updated = urllib.parse.quote(since.strftime("%Y-%m-%dT%H:%M:%SZ"), safe="")
    requests = _gitlab_list(api_fn, api_target, f"{project}/merge_requests?state=opened")
    for request in _gitlab_list(api_fn, api_target, f"{project}/merge_requests?state=merged&updated_after={updated}"):
        # コメントなどの後の更新でも`updated_at`は進むため、マージの時刻で絞り直す。 pyfltr: allow-comment(外部制約)
        merged_at = request.get("merged_at")
        if isinstance(merged_at, str) and datetime.datetime.fromisoformat(merged_at) >= since:
            requests.append(request)
    alerts: list[Alert] = []
    for request in requests:
        source, target = str(request.get("source_branch")), str(request.get("target_branch"))
        if (
            request.get("iid") is None
            or request.get("source_project_id") != request.get("target_project_id")
            or not (protected.fullmatch(source) and protected.fullmatch(target))
        ):
            continue
        detail = api_fn(api_target, f"{project}/merge_requests/{request['iid']}")
        pipeline = detail.get("head_pipeline") if isinstance(detail, dict) else None
        if not isinstance(pipeline, dict) or pipeline.get("id") is None:
            continue
        jobs = _gitlab_list(api_fn, api_target, f"{project}/pipelines/{pipeline['id']}/jobs?scope%5B%5D=failed")
        alerts.extend(
            _gitlab_promotion_alert(request, pipeline, job, repository, target_branch=source if source in branches else None)
            for job in jobs
            if job.get("allow_failure") is True and job.get("status") == "failed" and job.get("id") is not None
        )
    return alerts


def _gitlab_promotion_alert(request: dict, pipeline: dict, job: dict, repo: str, *, target_branch: str | None) -> Alert:
    name = str(job.get("name"))
    body = (
        f"昇格MR !{request['iid']}（`{request['source_branch']}`から`{request['target_branch']}`）の"
        f"最新のパイプラインで、失敗を許容するジョブ`{name}`が失敗している。\n\n"
        f"- ジョブのURL: {job.get('web_url', '')}\n"
        f"- MR: {request.get('web_url', '')}（{request.get('state')}）\n"
        f"- パイプライン: {pipeline.get('web_url', '')}（{pipeline.get('status')}）\n"
        f"- 検知日時: {_now_display()}\n\n"
        f"{_forge_cli.failure_next_action('gitlab', repo, str(job['id']), job=True, prefer_environment=True)}。"
    )
    return Alert(
        keys=(f"gitlab-mr-job:{request['iid']}:{urllib.parse.quote(name, safe='')}",),
        title=f"MR !{request['iid']}のジョブ{name}失敗",
        body=body,
        completion=f"ジョブ`{name}`の失敗の原因を決めて直すか、失敗を許容する理由を記録する。{_CLOSING}",
        diagnostics=functools.partial(_gitlab_job_diagnostics, repo, [job]),
        target_branch=target_branch,
    )


def _submission_entries(private_notes: pathlib.Path, target_repo: str, entry_type: str) -> Iterator[str]:
    for _, _, text, _, _ in _wi_entries.iter_entries(private_notes, WI_STATES, target_repo, entry_type, archive_states=()):
        yield text
    matcher = filters.TargetRepoMatcher(target_repo)
    for item in wi_archive.records(private_notes).values():
        metadata = item.metadata
        if entry_type != "all" and metadata["type"] != entry_type:
            continue
        if matcher.matches(metadata["target_repo"]) and not (private_notes / item.path).exists():
            yield EntryText.from_parsed("", (metadata, ""))


def existing_alert_keys(private_notes: pathlib.Path, target_repo: str) -> set[str]:
    return {key for text in _submission_entries(private_notes, target_repo, WI_TYPE_AWI) for key in parse_alert_keys(text)}


def existing_github_sources(private_notes: pathlib.Path, target_repo: str, *, entry_type: str = "all") -> set[str]:
    sources: set[str] = set()
    for text in _submission_entries(private_notes, target_repo, entry_type):
        parsed = parse_frontmatter(text)
        if parsed is not None and isinstance(source := parsed[0].get("github_source"), str):
            sources.add(source)
    return sources


def build_alert_message(target_repo_id: str, alert: Alert, branch: str | None = None) -> str:
    body = (
        f"# {alert.title}\n\n"
        "自動監視が未解決の事象を検知した。この事象を解消し、継続して行う自動チェックを正常な状態へ戻す。\n\n"
        "## 反映内容と反映先\n\n"
        f"検知した事象を発生させる条件と該当する実装を調査し、必要な是正と検証を行う。反映先は`{target_repo_id}`とする。\n\n"
        "## 調査結果と判断根拠\n\n検知元が返した識別子と詳細から、調査対象および検収場所を確定できる。\n\n"
        f"## 完成条件\n\n{alert.completion}\n\n"
        f"## 詳細\n\n{alert.details()}"
    )
    target_branch = alert.target_branch or branch
    branch_line = "" if target_branch is None else f"target_branch: {target_branch}\n"
    return (
        f"---\ntarget_repo: {target_repo_id}\n{branch_line}source: alert-monitor\nkind: bug\n"
        f"alert_keys: {','.join(alert.keys)}\n---\n\n{body}\n"
    )


def collect_new_alerts(
    repo_id: str,
    branch: str | None,
    private_notes: pathlib.Path,
    *,
    forge: str,
    run_list_fn: GhRunListFn = _run_gh_run_list,
    ci_list_fn: GlabCiListFn = _run_glab_ci_list,
    glab_api_fn: GlabApiFn = _run_glab_api,
    failures: list[str] | None = None,
    repository_url: str | None = None,
    include_repository_alerts: bool = True,
    branches: tuple[str, ...] = (),
    now: datetime.datetime | None = None,
) -> list[Alert]:
    host = repo_id.split("/", 1)[0]
    resolved_forge = forge if forge != "auto" else ("github" if host == "github.com" else "gitlab")
    repo_path = repo_id.split("/", 1)[1] if "/" in repo_id else repo_id
    candidates: list[Alert] = []

    def report_failure(message: str) -> None:
        if failures is not None:
            failures.append(message)
        else:
            _outcome.report_warning(message, next_action=ALERT_FAILURE_NEXT_ACTION)

    if branch is None:
        report_failure("CI監視対象ブランチを解決できません（追跡先とorigin/HEADが無い）")
    if resolved_forge == "github":
        if branch is not None:
            try:
                candidates.extend(collect_github_ci_failures(repo_id, branch, run_list_fn=run_list_fn))
            except AlertCollectError as exc:
                report_failure(f"GitHub CI状態の取得に失敗しました（{branch}）: {exc}")
            if include_repository_alerts:
                try:
                    candidates.extend(collect_github_schedule_failures(repo_id, {branch, *branches}, run_list_fn=run_list_fn))
                except AlertCollectError as exc:
                    report_failure(f"GitHubの定期実行の状態の取得に失敗しました: {exc}")
    else:
        if branch is not None:
            try:
                candidates.extend(collect_gitlab_ci_failures(repository_url or repo_id, branch, ci_list_fn=ci_list_fn))
            except AlertCollectError as exc:
                report_failure(f"GitLab CI状態の取得に失敗しました（{branch}）: {exc}")
        if include_repository_alerts:
            try:
                candidates.extend(
                    collect_gitlab_schedule_failures(host, repo_path, api_fn=glab_api_fn, repository_url=repository_url)
                )
            except AlertCollectError as exc:
                report_failure(f"GitLabのPipeline Scheduleの状態の取得に失敗しました: {exc}")
            try:
                candidates.extend(
                    collect_gitlab_promotion_failures(
                        host,
                        repo_path,
                        now=now or datetime.datetime.now(datetime.UTC),
                        branches=branches,
                        api_fn=glab_api_fn,
                        repository_url=repository_url,
                    )
                )
            except AlertCollectError as exc:
                report_failure(f"GitLabの昇格MRの状態の取得に失敗しました: {exc}")
    existing = existing_alert_keys(private_notes, repo_id)
    alerts: list[Alert] = []
    for alert in candidates:
        if all(key in existing for key in alert.keys):
            continue
        existing.update(alert.keys)
        alerts.append(alert)
    return alerts


def check_and_submit_alerts(
    private_notes: pathlib.Path,
    repo_id: str,
    local_path: pathlib.Path,
    *,
    forge: str,
    now: datetime.datetime,
    git_fn: GitCaptureFn = _run_git_capture,
    run_list_fn: GhRunListFn = _run_gh_run_list,
    ci_list_fn: GlabCiListFn = _run_glab_ci_list,
    glab_api_fn: GlabApiFn = _run_glab_api,
    failures: list[str] | None = None,
    branch: str | None = None,
    include_repository_alerts: bool = True,
    branches: tuple[str, ...] = (),
) -> AlertCheckResult:
    collected = [] if failures is None else failures
    start = len(collected)
    alerts: list[Alert] = []
    try:
        target_branch = branch if branch is not None else resolve_target_branch(local_path, git_fn=git_fn)
        repository_url = (
            _git_remote.origin_url(local_path, timeout=_GIT_SUBPROCESS_TIMEOUT)
            if forge == "gitlab" or forge == "auto" and not repo_id.startswith("github.com/")
            else None
        )
    except (OSError, subprocess.SubprocessError) as error:
        collected.append(f"CI監視対象のブランチとリモートを照会できません: {error}")
    else:
        alerts = collect_new_alerts(
            repo_id,
            target_branch,
            private_notes,
            forge=forge,
            run_list_fn=run_list_fn,
            ci_list_fn=ci_list_fn,
            glab_api_fn=glab_api_fn,
            failures=collected,
            repository_url=repository_url,
            include_repository_alerts=include_repository_alerts,
            branches=branches,
            now=now,
        )
    reasons = tuple(collected[start:])
    if failures is None and reasons:
        _outcome.report_warning("；".join(reasons), next_action=ALERT_FAILURE_NEXT_ACTION)
    if not alerts:
        return AlertCheckResult(0, reasons)
    generated = _add.add_entries(
        private_notes,
        messages=[build_alert_message(repo_id, alert, branch) for alert in alerts],
        target_repo=repo_id,
        source="alert-monitor",
        now=now,
    )
    return AlertCheckResult(len(generated), reasons)
