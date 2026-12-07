"""`atk wi check-alerts`によるCI失敗とアラートの確認と、定期確認の間隔の判定。  pyfltr: allow-comment"""

import argparse
import datetime
import hashlib
import pathlib
import time

from filelock import FileLock, Timeout

from agent_toolkit._atk import config_settings
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.loop import periodic
from agent_toolkit._atk.wi import alerts as _alerts
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import github_submission as _github_submission
from agent_toolkit._atk.wi import repo as _wi_repo
from agent_toolkit._common import state_paths
from agent_toolkit._common.atomic_file import atomic_write

PERIODIC_INTERVAL_SECONDS = periodic.INTERVAL_SECONDS


def _resolve_forge(repo_id: str, forge: str) -> str:
    if forge != "auto":
        return forge
    return "github" if repo_id.partition("/")[0] == "github.com" else "gitlab"


def claim_periodic_check(repo_id: str, forge: str) -> bool:
    if _resolve_forge(repo_id, forge) == "github":
        if _github_submission.canonical_source(repo_id, "issues", 1) is None:
            return False
        settings = config_settings.repository_settings(check_paths=False).get(repo_id, {})
        if settings.get("github_issues") is not True:
            return False
    key = f"wi-periodic-alerts-{hashlib.sha256(repo_id.lower().encode()).hexdigest()}"
    control = state_paths.state_dir()
    path = control / f"{key}.time"
    lock = control / "locks" / f"{key}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(lock, timeout=10):
            now = int(time.time())
            try:
                previous = int(path.read_text(encoding="utf-8"))
            except FileNotFoundError, ValueError:
                previous = -1
            if 0 <= previous <= now and now - previous < PERIODIC_INTERVAL_SECONDS:
                return False
            atomic_write(path, f"{now}\n")
    except Timeout:
        return False
    return True


def cmd_check_alerts(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> int:
    local_path = _wi_repo.resolve_local_worktree(args.target_repo)
    repo_id = _wi_repo.resolve_repo_id(None, cwd=local_path)
    next_action = (
        "診断に示した対象・ブランチ設定と`gh auth status`（GitLabは`glab auth status`）を確認し、"
        "`atk wi check-alerts`を再実行してください"
    )
    periodic = getattr(args, "periodic", False)
    if periodic:
        try:
            due = claim_periodic_check(repo_id, args.forge)
        except (OSError, ValueError) as error:
            _outcome.report_failure(f"定期確認の設定または状態を読めません: {error}", next_action=next_action)
            return 1
        if not due:
            _outcome.report_success(f"定期確認を省略しました: 対象={repo_id}")
            return 0
    settings = _wi_branches.registry().get(repo_id)

    branches: tuple[str | None, ...] = (None,) if settings is None else settings.branches
    submitted = 0
    failures: list[str] = []
    for branch in branches:
        result = _alerts.check_and_submit_alerts(
            private_notes,
            repo_id,
            local_path,
            forge=args.forge,
            now=now,
            next_action=next_action,
            branch=branch,
            include_repository_alerts=settings is None or branch == settings.default_branch,
        )
        submitted += result.submitted
        failures.extend(result.failures)
    if periodic and _resolve_forge(repo_id, args.forge) == "github":
        imported = _github_submission.check_and_submit(private_notes, repo_id, now=now)
        _outcome.report_success(f"GitHubのIssueとPRの取込: 対象={repo_id} WI投入={imported}件")
    scope = repo_id if settings is None else f"{repo_id}（系統: {', '.join(settings.branches)}）"
    message = f"CI失敗監視: 対象={scope} AWI投入={submitted}件"
    if failures:
        _outcome.report_failure(f"{message} 取得不能={len(failures)}種別", next_action=next_action)
        return 1
    _outcome.report_success(message)
    return 0
