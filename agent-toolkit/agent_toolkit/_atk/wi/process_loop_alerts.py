"""`atk wi check-alerts`によるCI失敗とアラートの確認と、GitHubのIssue・PRの取り込み。  pyfltr: allow-comment"""

import argparse
import datetime
import pathlib

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import alerts as _alerts
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import github_submission as _github_submission
from agent_toolkit._atk.wi import repo as _wi_repo


def _resolve_forge(repo_id: str, forge: str) -> str:
    if forge != "auto":
        return forge
    return "github" if repo_id.partition("/")[0] == "github.com" else "gitlab"


def cmd_check_alerts(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> int:
    local_path = _wi_repo.resolve_local_worktree(args.target_repo)
    repo_id = _wi_repo.resolve_repo_id(None, cwd=local_path)
    next_action = (
        "診断に示した対象・ブランチ設定と`gh auth status`（GitLabは`glab auth status`）を確認し、"
        "`atk wi check-alerts`を再実行してください"
    )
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
    import_failed = False
    if _resolve_forge(repo_id, args.forge) == "github":
        imported = _github_submission.check_and_submit(private_notes, repo_id, now=now)
        import_failed = imported.failed
        if imported.enabled and not imported.failed:
            _outcome.report_success(f"GitHubのIssueとPRの取込: 対象={repo_id} WI投入={imported.submitted}件")
    scope = repo_id if settings is None else f"{repo_id}（系統: {', '.join(settings.branches)}）"
    message = f"CI失敗監視: 対象={scope} AWI投入={submitted}件"
    if failures:
        _outcome.report_failure(f"{message} 取得不能={len(failures)}種別", next_action=next_action)
        return 1
    _outcome.report_success(message)
    return 1 if import_failed else 0
