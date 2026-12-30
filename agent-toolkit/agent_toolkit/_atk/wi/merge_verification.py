from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import pathlib
import re
import subprocess
from collections.abc import Sequence
from typing import NamedTuple

import yaml

from agent_toolkit._atk import commit_ci, config_repositories, config_settings, outcome, wait_ci_forge
from agent_toolkit._atk.wait_ci_records import JobRecord, RunRecord
from agent_toolkit._atk.wi import branches, frontmatter, merge_ci_failures, sync
from agent_toolkit._atk.wi.mutations.targets import resolve_editable_targets
from agent_toolkit._common import diagnostic_redaction
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote

_SHA = re.compile(r"[a-f0-9]{40}")
_TIMEOUT = 30.0
_TEST_JOB = re.compile(r"test", re.IGNORECASE)
_RETRY = (
    "対象ブランチと完全OIDのCIを確認する。"
    "保留されていないマージ用WIでは、CIの失敗・未確認を取り込みを止める理由にせず、"
    "`agent-toolkit:process-wi/references/integration.md`「マージ用AWIの処理」に従って取り込む"
)

type MergeInput = tuple[object, object, object, object]
_PUBLISH_CI = "取り込み先ブランチへのプッシュ後、公開工程のCI成功を確認する"


class PendingCiError(ActionableError):
    def __init__(self, reason: str, *, registered: bool) -> None:
        super().__init__(reason, next_action=_RETRY)
        self.registered = registered


class FailedCiError(ActionableError):
    pass


class Verification(NamedTuple):
    message: str
    info: str | None = None


def merge_input(text: str) -> MergeInput | None:
    parsed = frontmatter.parse_frontmatter(text)
    if parsed is None:
        return None
    data = parsed[0]
    if "merge_branch" not in data:
        return None
    return (
        data.get("target_repo"),
        data.get("merge_branch"),
        data.get("merge_local_verification"),
        data.get("merge_ci_workflow", "CI"),
    )


def _check_local_evidence(reference: object, repository: str, sha: str) -> str:
    if not isinstance(reference, str) or not pathlib.Path(reference).is_absolute():
        raise ActionableError(
            Check.MISTAKE.explain("対象OIDで必要なCIを動かせない設定だが、同等の検証結果が無い"),
            next_action="同じOIDで同等の検証を実行し、merge_local_verificationへ検証記録の絶対パスを指定する",
        )
    try:
        raw = pathlib.Path(reference).read_bytes()
        record = json.loads(raw)
        if (
            not isinstance(record, dict)
            or record.get("target_repo") != repository
            or record.get("commit") != sha
            or not isinstance(exit_code := record.get("exit_code"), int)
            or isinstance(exit_code, bool)
            or exit_code != 0
            or not isinstance(argv := record.get("argv"), list)
            or not argv
            or not all(isinstance(value, str) and value for value in argv)
            or pathlib.Path(argv[0]).name in {"true", "true.exe", ":", "echo", "echo.exe"}
            or not isinstance(output := record.get("output"), str)
            or not pathlib.Path(output).is_absolute()
            or not pathlib.Path(output).is_file()
            or not isinstance(review := record.get("review"), str)
            or not pathlib.Path(review).is_absolute()
        ):
            raise ValueError(
                Check.MISTAKE.explain("リポジトリ、OID、終了値、コマンド、出力、独立コンテキストレビューのいずれかが一致しない")
            )
        if not pathlib.Path(output).read_bytes().strip():
            raise ValueError(Check.MISTAKE.explain("検証の出力が空"))
        reviewed = pathlib.Path(review).read_text(encoding="utf-8").splitlines()
        if not all(
            line in reviewed
            for line in (
                "状態: completed",
                f"レビューHEAD: {sha}",
                "未解決の指摘数: 0",
                f"同等検証記録SHA-256: {hashlib.sha256(raw).hexdigest()}",
            )
        ):
            raise ValueError(Check.MISTAKE.explain("独立コンテキストレビューで対象OIDの同等検証記録を確認していない"))
    except (OSError, ValueError, TypeError) as error:
        raise ActionableError(f"同等の検証記録を受理できない: {error}", next_action=for_error(error, hint=_RETRY)) from error
    return f"CI非対象。対象OID {sha} の同等検証記録: {reference}"


def _configured_checks_executed(jobs: Sequence[JobRecord]) -> bool:
    if not jobs or any(not isinstance(job.get("name"), str) for job in jobs):
        return False
    return all(
        job.get("conclusion") == "success"
        or job.get("allowFailure") is True
        or (job.get("conclusion") == "skipped" and _TEST_JOB.search(job["name"]) is None)
        for job in jobs
    ) and any(job.get("conclusion") == "success" for job in jobs)


def _might_push(on: object, branch: str) -> bool:
    if isinstance(on, str):
        return on == "push"
    if isinstance(on, list):
        return "push" in on
    if not isinstance(on, dict) or not on:
        return True
    if "push" not in on:
        return False
    setting = on["push"]
    if not isinstance(setting, dict):
        return True
    if "branches" in setting and "branches-ignore" in setting:
        return True
    if "branches" in setting:
        patterns = setting["branches"]
        return (
            not isinstance(patterns, list)
            or not patterns
            or any(
                not isinstance(item, str) or re.fullmatch(r"[A-Za-z0-9_./-]+", item) is None or item == branch
                for item in patterns
            )
        )
    ignored = setting.get("branches-ignore")
    return not (isinstance(ignored, list) and branch in ignored)


def _github_worktree(repository: str) -> pathlib.Path:
    repo_id = git_remote.normalize_remote_url(repository)
    with contextlib.suppress(ValueError):
        current = config_repositories.locate(pathlib.Path.cwd())
        if current and current.repo_id == repo_id:
            return current.worktree
    settings = config_settings.repository_settings(check_paths=False, read_only=True)
    path = settings.get(repo_id, {}).get("path")
    if path:
        location = config_repositories.locate(pathlib.Path(path))
        if location and location.repo_id == repo_id:
            return location.worktree
    raise ActionableError(
        f"originが対象と一致する作業ツリーがない（登録先: {path or 'なし'}）",
        next_action="対象の作業ツリーで再実行するか、`atk config repos list`でpathとoriginの対応を確認してください",
    )


def _github_workflows(repository: str, sha: str) -> list[tuple[str, object]] | None:
    try:
        tree = _github_worktree(repository)
        rows = (
            git_command.run(
                ["ls-tree", "-r", "-z", "--name-only", sha, "--", ".github/workflows"],
                cwd=tree,
                check=True,
                capture_output=True,
                timeout=_TIMEOUT,
            )
            .stdout.decode("utf-8")
            .split("\0")
        )
        paths = [
            path
            for raw in rows
            if raw
            and (path := pathlib.PurePosixPath(raw)).parent.as_posix() == ".github/workflows"
            and path.suffix in {".yaml", ".yml"}
        ]
        workflows: list[tuple[str, object]] = []
        for file in paths:
            source = git_command.run(
                ["show", f"{sha}:{file.as_posix()}"], cwd=tree, check=True, capture_output=True, timeout=_TIMEOUT
            ).stdout.decode("utf-8")
            workflow = yaml.load(source, Loader=yaml.BaseLoader)  # noqa: S506
            if not isinstance(workflow, dict):
                return None
            name = workflow.get("name", file.as_posix())
            if not isinstance(name, str):
                return None
            workflows.append((name, workflow.get("on")))
    except (OSError, subprocess.SubprocessError, ValueError, yaml.YAMLError) as error:
        target = diagnostic_redaction.redact_secrets(repository)
        outcome.report_warning(
            f"{target}の作業ツリーで対象OID {sha} のワークフローを確認できない: {_workflow_failure_reason(error)}",
            next_action=for_error(
                error, known="対象の作業ツリーで指定したOIDを取得し、ワークフローの定義を確認してから再実行してください"
            ),
        )
        return None
    return workflows


def _workflow_failure_reason(error: Exception) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        reason = f"Gitが終了コード{error.returncode}で失敗"
        stderr = error.stderr.decode("utf-8", errors="replace") if isinstance(error.stderr, bytes) else error.stderr
        if stderr and stderr.strip():
            detail = diagnostic_redaction.diagnostic_excerpt(stderr.strip(), tail_chars=600, collapse_whitespace=True)
            return f"{reason}: {detail}"
        return reason
    if isinstance(error, subprocess.TimeoutExpired):
        return f"Gitが{error.timeout:g}秒でタイムアウト"
    if isinstance(error, yaml.YAMLError):
        return "ワークフローのYAMLを解析できない"
    return diagnostic_redaction.redact_secrets(str(error))


def _github_push_confirmed(workflows: Sequence[tuple[str, object]], workflow: str, branch: str) -> bool:
    events = [on for name, on in workflows if name == workflow]
    if len(events) != 1:
        return False
    on = events[0]
    if isinstance(on, str):
        return on == "push"
    if isinstance(on, list):
        return "push" in on
    if not isinstance(on, dict) or "push" not in on:
        return False
    settings = on["push"]
    if settings == "":
        return True
    if not isinstance(settings, dict) or settings.keys() - {"branches", "branches-ignore", "tags", "tags-ignore"}:
        return False
    if "branches" in settings and "branches-ignore" in settings:
        return False
    for key in ("branches", "branches-ignore"):
        if key in settings:
            patterns = settings[key]
            if (
                not isinstance(patterns, list)
                or not patterns
                or any(not isinstance(pattern, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", pattern) for pattern in patterns)
            ):
                return False
            return _might_push(on, branch)
    return not settings


def validate_input(inputs: MergeInput) -> tuple[str, str, object, str]:
    repository, branch, local, workflow = inputs
    if (
        not isinstance(repository, str)
        or not isinstance(branch, str)
        or not branch
        or branch.startswith("-")
        or not isinstance(workflow, str)
        or not workflow.strip()
    ):
        raise ActionableError(Check.MISTAKE.explain("対象リポジトリとブランチが必要"), next_action=_RETRY)
    try:
        git_remote.parse_remote_location(repository)
    except ValueError as error:
        raise ActionableError(
            Check.MISTAKE.explain("対象リポジトリの形式が不正"), next_action=for_error(error, hint=_RETRY)
        ) from error
    return repository, branch, local, workflow


def _no_run_verification(
    text: str, repository: str, forge: str, location: str, branch: str, sha: str, workflow: str
) -> Verification | None:
    config_missing = False
    workflows = []
    if forge == "github":
        workflows = _github_workflows(repository, sha) or []
        excluded = bool(workflows) and not any(_might_push(on, branch) for _, on in workflows)
        absent = excluded or wait_ci_forge.github_ci_configured(location, sha, _TIMEOUT) is False
    else:
        errors = wait_ci_forge.gitlab_ci_exclusion(location, sha, branch, _TIMEOUT, include_missing_config=True)
        absent = errors is not None
        config_missing = errors == ["Missing CI config file"]
    if absent:
        target_branch = branches.stored(text)
        if target_branch is None and not config_missing:
            target_branch = branches.effective(text, repository, branches.registry())
        if not config_missing and target_branch and target_branch != branch:
            if forge == "github":
                publish_ci = _github_push_confirmed(workflows, workflow, target_branch)
            else:
                publish_ci = _gitlab_push_confirmed(location, sha, target_branch)
            if publish_ci:
                return Verification(
                    f"対象OID {sha} は候補のCIの対象外",
                    f"{target_branch}: {_PUBLISH_CI}",
                )
        return None
    raise PendingCiError(f"対象OID {sha} のプッシュ時のCIが未確認", registered=False)


def _gitlab_push_confirmed(location: str, sha: str, branch: str) -> bool:
    lint = wait_ci_forge.gitlab_ci_lint(location, sha, branch, _TIMEOUT)
    if not (
        lint
        and lint.get("valid") is True
        and isinstance(lint.get("jobs"), list)
        and lint["jobs"]
        and isinstance(merged := lint.get("merged_yaml"), str)
        and merged.strip()
    ):
        return False
    candidate = wait_ci_forge.gitlab_ci_lint(location, sha, branch, _TIMEOUT, dry_run=False)
    return bool(
        candidate
        and candidate.get("valid") is True
        and candidate.get("merged_yaml") == merged
        and _gitlab_rules_independent_of_commit(merged)
    )


def _gitlab_rules_independent_of_commit(merged: str) -> bool:
    try:
        config = yaml.load(merged, Loader=yaml.BaseLoader)  # noqa: S506
    except yaml.YAMLError:
        return False
    if not isinstance(config, dict):
        return False
    branch_context = {
        "CI_COMMIT_BRANCH",
        "CI_COMMIT_REF_NAME",
        "CI_COMMIT_REF_PROTECTED",
        "CI_COMMIT_TAG",
        "CI_DEFAULT_BRANCH",
        "CI_PIPELINE_SOURCE",
    }
    pending: list[object] = [config]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, dict):
            if node.keys() & {"changes", "exists", "only", "except"}:
                return False
            if isinstance(condition := node.get("if"), str):
                variables = set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", condition))
                if variables - branch_context:
                    return False
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return True


def _run_groups(runs: list[RunRecord], fetched: list[RunRecord], sha: str) -> list[list[RunRecord]]:
    by_id = {run.get("databaseId"): run for run in fetched}
    groups = []
    for run in runs:
        group = [run]
        for child_id in run.get("downstreamPipelineIds", ()):
            child = by_id.get(child_id)
            if child is None or child.get("headSha") != sha:
                raise ActionableError(f"対象OID {sha} の子パイプラインを確認できない: {child_id}", next_action=_RETRY)
            group.append(child)
        groups.append(group)
    return groups


def _check_ci(text: str, repository: str, branch: str, sha: str, workflow: str) -> Verification | None:
    try:
        forge, location = wait_ci_forge.resolve_forge("auto", repository)
        events = ("push", "workflow_dispatch") if forge == "github" else ("push", "api", "web")
        groups: list[list[RunRecord]] = []

        def required(fetched: list[RunRecord]) -> list[RunRecord]:
            roots = [
                run
                for run in fetched
                if run.get("event") in events and (forge != "github" or run.get("workflowName") == workflow)
            ]
            groups.extend(_run_groups(roots, fetched, sha))
            return [run for group in groups for run in group]

        ci = commit_ci.query(forge, location, branch, sha, _TIMEOUT, select=required)
        if ci.state is commit_ci.State.UNREGISTERED:
            return _no_run_verification(text, repository, forge, location, branch, sha, workflow)
        if ci.state is commit_ci.State.RUNNING:
            raise PendingCiError(f"対象OID {sha} のCIが終わっていない: {ci.describe()}", registered=True)
        jobs = wait_ci_forge.gh_job_list if forge == "github" else wait_ci_forge.glab_job_list
        if ci.state is not commit_ci.State.SUCCESS:
            detail = merge_ci_failures.describe(forge, location, ci.runs, jobs, _TIMEOUT)
            raise FailedCiError(f"対象OID {sha} のCIが成功していない: {ci.describe()}{detail}", next_action=_RETRY)
        runs = [group[0] for group in groups]
        if not all(
            _configured_checks_executed([job for run in group for job in jobs(location, run, _TIMEOUT)]) for group in groups
        ):
            raise ActionableError(Check.MISTAKE.explain(f"対象OID {sha} の実ジョブの成功を確認できない"), next_action=_RETRY)
    except wait_ci_forge.RunListError as error:
        raise ActionableError(f"対象OIDのCIを取得できない: {error}", next_action=_RETRY) from error
    push_count = sum(run.get("event") == "push" for run in runs)
    kind = "プッシュ時" if push_count == len(runs) else "プッシュ時・手動起動" if push_count else "手動起動"
    return Verification(f"対象OID {sha} の{kind}のCI成功: {', '.join(str(run['databaseId']) for run in runs)}")


def check(text: str, *, head: str) -> Verification:
    inputs = merge_input(text)
    if inputs is None:
        raise ActionableError(
            Check.MISTAKE.explain("マージ用WIの情報が無い"), next_action="対象リポジトリとmerge_branchを保存する"
        )
    repository, branch, local, workflow = validate_input(inputs)
    sha = head
    if _SHA.fullmatch(sha) is None:
        raise ActionableError(Check.MISTAKE.explain("取得した先端の完全OIDが必要"), next_action=_RETRY)
    return _check_ci(text, repository, branch, sha, workflow) or Verification(_check_local_evidence(local, repository, sha))


def cmd_verify_merge(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    with sync.repo_lock(private_notes):
        (path,) = resolve_editable_targets([args.filename], private_notes)
        content = frontmatter.decode_entry_text(path.read_bytes())
    try:
        verified = check(content, head=args.head)
    except ActionableError as error:
        outcome.report_failure(str(error), next_action=error.next_action)
        raise SystemExit(1) from error
    outcome.report_success(verified.message)
    if verified.info is not None:
        outcome.report_info(verified.info)
