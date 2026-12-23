from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import subprocess
from collections.abc import Sequence
from typing import NamedTuple

import yaml

from agent_toolkit._atk import outcome, wait_ci_forge, wait_ci_polling
from agent_toolkit._atk.wait_ci_records import JobRecord, RunRecord
from agent_toolkit._atk.wi import branches, frontmatter, merge_ci_failures, sync
from agent_toolkit._atk.wi.mutations.targets import resolve_editable_targets
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote

_SHA = re.compile(r"[a-f0-9]{40}")
_TIMEOUT = 15.0
# 条件付きのジョブのskipは許し、試験のジョブのskipは検証の欠落として拒否する。  pyfltr: allow-comment
_TEST_JOB = re.compile(r"test", re.IGNORECASE)
# dotfilesのCIは、結果をまとめるだけの次のjobをmasterへのリリース以外で飛ばし、名前は式のまま返る。  pyfltr: allow-comment
# `test-linux`は1つのjobへまとめて飛ばさなくなったが、まとめる前のrunを読むために残す。  pyfltr: allow-comment
# まとめる元のjobは同じ一覧に別にあるため、検証の欠落にも非所有のrunにも数えない。  pyfltr: allow-comment
_SKIPPED_RESULT_JOB = re.compile(
    r"needs\.[\w-]+\.outputs\.\w+ == 'false' && '(?P<name>"
    r"test-linux|test-windows|browser-e2e|(?:python-lint|pytest|pytest-toolkit) \(\d+\.\d+\)"
    r") \(non-owner\)' \|\| '(?P=name)'"
)
_RETRY = (
    "対象ブランチと完全OIDのCIを確認する。"
    "保留されていないマージ用WIでは、CIの失敗・未確認を取り込みを止める理由にせず、"
    "`agent-toolkit:process-wi/references/integration.md`「マージ用AWIの処理」に従って取り込む"
)

type MergeInput = tuple[object, object, object, object]
_PUBLISH_CI = "取り込み先ブランチへのpush後、公開工程のCI成功を確認する"


class PendingCiError(ActionableError):
    """CIの結果がまだ出ていない。後で同じ照合をすれば決まる。  pyfltr: allow-comment"""

    def __init__(self, reason: str, *, registered: bool) -> None:
        super().__init__(reason, next_action=_RETRY)
        self.registered = registered


class FailedCiError(ActionableError):
    """対象OIDのCIが終わり、失敗した実行がある。  pyfltr: allow-comment"""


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
            or not isinstance(record.get("output_sha256"), str)
        ):
            raise ValueError(
                Check.MISTAKE.explain("リポジトリ、OID、終了値、コマンド、出力、独立コンテキストレビューのいずれかが一致しない")
            )
        captured = pathlib.Path(output).read_bytes()
        if not captured.strip() or hashlib.sha256(captured).hexdigest() != record["output_sha256"]:
            raise ValueError(Check.MISTAKE.explain("出力が空か、検証記録のSHA-256と一致しない"))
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
        raise ActionableError(f"同等の検証記録を受理できない: {error}", next_action=_RETRY) from error
    return f"CI非対象。対象OID {sha} の同等検証記録: {reference}"


def _configured_checks_executed(jobs: Sequence[JobRecord]) -> bool:
    jobs = [
        job for job in jobs if not (job.get("conclusion") == "skipped" and _SKIPPED_RESULT_JOB.fullmatch(str(job.get("name"))))
    ]
    if not jobs or any(not isinstance(name := job.get("name"), str) or "(non-owner)" in name for job in jobs):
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


def _github_workflows(sha: str) -> list[tuple[str, object]] | None:
    try:
        rows = (
            git_command.run(
                ["ls-tree", "-r", "-z", "--name-only", sha, "--", ".github/workflows"],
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
                ["show", f"{sha}:{file.as_posix()}"], check=True, capture_output=True, timeout=_TIMEOUT
            ).stdout.decode("utf-8")
            workflow = yaml.load(source, Loader=yaml.BaseLoader)  # noqa: S506
            if not isinstance(workflow, dict):
                return None
            name = workflow.get("name", file.as_posix())
            if not isinstance(name, str):
                return None
            workflows.append((name, workflow.get("on")))
    except OSError, subprocess.SubprocessError, UnicodeError, ValueError, yaml.YAMLError:
        return None
    return workflows


def _declared_github_exclusion(sha: str, branch: str) -> bool:
    workflows = _github_workflows(sha)
    return bool(workflows) and not any(_might_push(on, branch) for _, on in workflows or ())


def _github_push_confirmed(sha: str, workflow: str, branch: str) -> bool:
    workflows = _github_workflows(sha)
    events = [on for name, on in workflows or () if name == workflow]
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
        raise ActionableError(Check.MISTAKE.explain("対象リポジトリの形式が不正"), next_action=_RETRY) from error
    return repository, branch, local, workflow


def _no_run_verification(
    text: str, repository: str, forge: str, location: str, branch: str, sha: str, workflow: str
) -> Verification | None:
    config_missing = False
    if forge == "github":
        absent = (
            _declared_github_exclusion(sha, branch) or wait_ci_forge._github_ci_configured(location, sha, _TIMEOUT) is False
        )
    else:
        errors = wait_ci_forge._gitlab_ci_exclusion(location, sha, branch, _TIMEOUT, include_missing_config=True)
        absent = errors is not None
        config_missing = errors == ["Missing CI config file"]
    if absent:
        target_branch = branches.stored(text)
        if target_branch is None and not config_missing:
            target_branch = branches.effective(text, repository, branches.registry())
        if not config_missing and target_branch and target_branch != branch:
            if forge == "github":
                publish_ci = _github_push_confirmed(sha, workflow, target_branch)
            else:
                publish_ci = _gitlab_push_confirmed(location, sha, target_branch)
            if publish_ci:
                return Verification(
                    f"対象OID {sha} は作業ブランチのCI対象外",
                    f"{target_branch}: {_PUBLISH_CI}",
                )
        return None
    raise PendingCiError(f"対象OID {sha} のpush CIが未確認", registered=False)


def _gitlab_push_confirmed(location: str, sha: str, branch: str) -> bool:
    # dry runのlocal includeは取り込み先の内容を読み得る。候補OIDの静的展開と照合する。 pyfltr: allow-comment
    lint = wait_ci_forge._gitlab_ci_lint(location, sha, branch, _TIMEOUT)
    if not (
        lint
        and lint.get("valid") is True
        and isinstance(lint.get("jobs"), list)
        and lint["jobs"]
        and isinstance(merged := lint.get("merged_yaml"), str)
        and merged.strip()
    ):
        return False
    candidate = wait_ci_forge._gitlab_ci_lint(location, sha, branch, _TIMEOUT, dry_run=False)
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
        forge, location = wait_ci_forge._resolve_forge("auto", repository)
        fetch = wait_ci_forge._default_run_list_fn(forge, location, branch, _TIMEOUT)
        fetched = fetch(sha)
        if len(fetched) >= 1000:
            raise ActionableError("CI一覧が取得上限1000件に達し、必要な実行を確定できない", next_action=_RETRY)
        events = ("push", "workflow_dispatch") if forge == "github" else ("push", "api", "web")
        runs = [
            run
            for run in fetched
            if run.get("headSha") == sha
            and run.get("event") in events
            and (forge != "github" or run.get("workflowName") == workflow)
        ]
        wait_ci_polling._run_ids(runs)
        superseded = wait_ci_polling._superseded_cancelled_ids(runs)
        runs = [run for run in runs if run["databaseId"] not in superseded]
        if not runs:
            return _no_run_verification(text, repository, forge, location, branch, sha, workflow)
        groups = _run_groups(runs, fetched, sha) if forge == "gitlab" else [[run] for run in runs]
        members = [run for group in groups for run in group]
        if any(run.get("status") != "completed" or run.get("conclusion") != "success" for run in members):
            states = ", ".join(f"{run['databaseId']}:{run.get('status')}/{run.get('conclusion')}" for run in members)
            if all(run.get("status") != "completed" or run.get("conclusion") == "success" for run in members):
                raise PendingCiError(f"対象OID {sha} のCIが終わっていない: {states}", registered=True)
            jobs_of = wait_ci_forge._gh_job_list if forge == "github" else wait_ci_forge._glab_job_list
            detail = merge_ci_failures.describe(forge, location, members, jobs_of, _TIMEOUT)
            raise FailedCiError(f"対象OID {sha} のCIが成功していない: {states}{detail}", next_action=_RETRY)
        jobs = wait_ci_forge._gh_job_list if forge == "github" else wait_ci_forge._glab_job_list
        if not all(
            _configured_checks_executed([job for run in group for job in jobs(location, run, _TIMEOUT)]) for group in groups
        ):
            raise ActionableError(Check.MISTAKE.explain(f"対象OID {sha} の実ジョブの成功を確認できない"), next_action=_RETRY)
    except wait_ci_forge.RunListError as error:
        raise ActionableError(f"対象OIDのCIを取得できない: {error}", next_action=_RETRY) from error
    push_count = sum(run.get("event") == "push" for run in runs)
    kind = "push" if push_count == len(runs) else "push・手動起動" if push_count else "手動起動"
    return Verification(f"対象OID {sha} の{kind} CI成功: {', '.join(str(run['databaseId']) for run in runs)}")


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
