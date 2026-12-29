import argparse
import datetime
import pathlib
import re
import shlex
import subprocess

from agent_toolkit._atk import config_repositories, config_settings, publisher
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.wi import alerts as _alerts
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import github_submission as _github_submission
from agent_toolkit._atk.wi import model_price_alerts as _model_price_alerts
from agent_toolkit._atk.wi import public_post_alerts
from agent_toolkit._atk.wi import repo as _wi_repo
from agent_toolkit._common.next_action import ActionableError

_CI_SUBMITTED = re.compile(r"CI失敗監視: .* AWI投入=(\d+)件")


def submitted_ci_failures(output: str) -> int:
    return sum(int(count) for count in _CI_SUBMITTED.findall(output))


def _resolve_forge(repo_id: str, forge: str) -> str:
    if forge != "auto":
        return forge
    return "github" if repo_id.partition("/")[0] == "github.com" else "gitlab"


def cmd_check_alerts(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> int:
    if args.configured_repos:
        failed = False
        checked = 0
        for repo_id, item in config_settings.repository_settings(check_paths=False).items():
            if not item["process_loop"] or not item.get("path"):
                continue
            checked += 1
            try:
                location = config_repositories.locate(pathlib.Path(item["path"]))
            except OSError, ValueError:
                location = None
            if location is None or location.repo_id != repo_id:
                _outcome.report_failure(
                    f"対象={repo_id} 登録と一致する作業ツリーを確認できません",
                    next_action="atk config repos listで登録先を確認し、対象を指定して再実行してください",
                )
                failed = True
                continue
            status = _check_repository(
                private_notes,
                now,
                args.forge,
                repo_id,
                location.worktree,
                config_repositories.branch_settings(item),
                grouped=True,
            )
            if status:
                failed = True
        if not checked:
            _outcome.report_success("process-loopの対象はありません")
        if not publication_scope.publishing_place():
            _outcome.report_success("公開投稿と単価表の照合: 対象外（公開担当の場所が行う）")
            return int(failed)
        if not public_post_alerts.check(private_notes, now):
            failed = True
        prices = _model_price_alerts.check_and_submit(private_notes, now=now)
        if prices.appended is not None:
            _outcome.report_success(f"単価表に無いモデルの監視: 着手前のAWIへ追記={prices.appended}")
        elif prices.skipped is None:
            _outcome.report_success(f"単価表に無いモデルの監視: AWI投入={prices.submitted}件")
        else:
            _outcome.report_success(f"単価表に無いモデルの監視: 対象外（{prices.skipped}）")
        return int(failed)
    local_path = _wi_repo.resolve_local_worktree(args.target_repo)
    repo_id = _wi_repo.resolve_repo_id(None, cwd=local_path)
    return _check_repository(
        private_notes, now, args.forge, repo_id, local_path, _wi_branches.registry().get(repo_id), grouped=False
    )


def _check_repository(
    private_notes: pathlib.Path,
    now: datetime.datetime,
    forge: str,
    repo_id: str,
    local_path: pathlib.Path,
    settings: config_repositories.BranchSettings | None,
    *,
    grouped: bool,
) -> int:
    next_action = (
        "診断に示した対象・ブランチ設定と`gh auth status`（GitLabは`glab auth status`）を確認し、"
        f"`atk wi check-alerts --target-repo {shlex.quote(str(local_path))} --forge {forge}`を再実行してください"
    )

    if not publication_scope.responsible(repo_id):
        _outcome.report_success(
            f"CI失敗監視とIssue・PRの取込: 対象={repo_id} 対象外（公開担当は{publisher.get_publisher(repo_id)}）"
        )
        return 0
    branches: tuple[str | None, ...] = (None,) if settings is None else settings.branches
    submitted = 0
    import_failed = False
    import_result = ""
    failures: list[str] = []
    try:
        for branch in branches:
            result = _alerts.check_and_submit_alerts(
                private_notes,
                repo_id,
                local_path,
                forge=forge,
                now=now,
                failures=failures,
                branch=branch,
                include_repository_alerts=settings is None or branch == settings.default_branch,
                branches=() if settings is None else settings.branches,
            )
            submitted += result.submitted
        if _resolve_forge(repo_id, forge) == "github":
            imported = _github_submission.check_and_submit(private_notes, repo_id, now=now)
            import_failed = imported.failed
            if grouped and not imported.enabled:
                import_result = " Issue・PR取込=無効"
            if imported.enabled and not imported.failed:
                _outcome.report_success(f"GitHubのIssueとPRの取込: 対象={repo_id} WI投入={imported.submitted}件")
    except (OSError, subprocess.SubprocessError, ActionableError) as error:
        if not grouped:
            raise
        failures.append(f"監視・保存失敗: {error}")
    finally:
        scope = repo_id if settings is None else f"{repo_id}（ブランチ: {', '.join(settings.branches)}）"
        message = f"CI失敗監視: 対象={scope} AWI投入={submitted}件{import_result}"
        if failures:
            details = "；".join(" ".join(failure.splitlines()) for failure in failures)
            _outcome.report_failure(f"{message} 取得不能={len(failures)}種別: {details}", next_action=next_action)
    if failures:
        return 1
    _outcome.report_success(message)
    return 1 if import_failed else 0
