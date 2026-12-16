"""自ホストのdotfilesの公開候補を選定し、検収済みの版へ更新する共通実装。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import shutil
import subprocess
from collections.abc import Callable
from typing import Literal

from agent_toolkit._atk.loop import children
from agent_toolkit._common import process_tree
from agent_toolkit._git import remote as git_remote

_RUN_SEARCH_LIMIT = 30
_COMMAND_TIMEOUT = 120
_UPDATE_TIMEOUT = 600

CandidateStatus = Literal["update", "up_to_date", "no_candidate", "error"]
UpdateStatus = Literal["updated", "failed", "no_candidate", "up_to_date"]


@dataclasses.dataclass(frozen=True)
class CandidateResult:
    status: CandidateStatus
    candidate: str | None = None
    branch: str | None = None
    reason: str = ""


@dataclasses.dataclass(frozen=True)
class UpdateResult:
    status: UpdateStatus
    candidate: str | None = None
    branch: str | None = None
    reason: str = ""
    exit_code: int | None = None
    versions_exit_code: int | None = None


CommandRunner = Callable[[list[str], pathlib.Path, float], subprocess.CompletedProcess[str]]


def _default_run(argv: list[str], cwd: pathlib.Path, timeout: float) -> subprocess.CompletedProcess[str]:
    return process_tree.run_with_timeout(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )


def _github_repo_slug(repo: pathlib.Path, run: CommandRunner) -> str | None:
    completed = run(["git", "remote", "get-url", "origin"], repo, _COMMAND_TIMEOUT)
    if completed.returncode != 0:
        return None
    try:
        normalized = git_remote.normalize_remote_url(completed.stdout.strip())
    except ValueError:
        return None
    if normalized.startswith("github.com/"):
        return normalized.removeprefix("github.com/")
    return None


def _first_attempt_succeeded(repo: pathlib.Path, slug: str, run_id: int, run: CommandRunner) -> bool:
    completed = run(["gh", "api", f"repos/{slug}/actions/runs/{run_id}/attempts/1"], repo, _COMMAND_TIMEOUT)
    if completed.returncode != 0:
        return False
    try:
        payload = json.loads(completed.stdout)
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("status") == "completed" and payload.get("conclusion") == "success"


def _select_develop_candidate(repo: pathlib.Path, slug: str, upstream: str, run: CommandRunner) -> tuple[str | None, str]:
    completed = run(
        [
            "gh",
            "run",
            "list",
            "-R",
            slug,
            "--branch",
            "develop",
            "--event",
            "push",
            "--workflow",
            "CI",
            "--json",
            "databaseId,headSha,status,conclusion",
            "--limit",
            str(_RUN_SEARCH_LIMIT),
        ],
        repo,
        _COMMAND_TIMEOUT,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip() or f"終了コード{completed.returncode}"
        return None, f"CI runを照会できない: {detail}"
    try:
        runs = json.loads(completed.stdout)
    except ValueError as error:
        return None, f"CI run一覧を解釈できない: {error}"
    if not isinstance(runs, list) or not runs:
        return None, "developのpushのCI runが見つからない"

    seen: set[str] = set()
    for item in runs:
        if not isinstance(item, dict):
            continue
        sha = item.get("headSha")
        run_id = item.get("databaseId")
        if not isinstance(sha, str) or not isinstance(run_id, int) or sha in seen:
            continue
        seen.add(sha)
        ancestor = run(["git", "merge-base", "--is-ancestor", sha, upstream], repo, _COMMAND_TIMEOUT)
        if ancestor.returncode != 0:
            continue
        if _first_attempt_succeeded(repo, slug, run_id, run):
            return sha, ""
    return None, "初回のCIが完了・成功した公開候補が見つからない"


def _select_master_candidate(repo: pathlib.Path, upstream: str, run: CommandRunner) -> tuple[str | None, str]:
    completed = run(["git", "rev-parse", "--verify", f"{upstream}^{{commit}}"], repo, _COMMAND_TIMEOUT)
    if completed.returncode != 0:
        return None, f"追跡ref {upstream} の先端を取得できない"
    return completed.stdout.strip(), ""


def _versions_up_to_date(repo: pathlib.Path, candidate: str, branch: str, run: CommandRunner) -> tuple[bool, int]:
    completed = run(
        children.argv(["serve", "versions", "--published", candidate, "--published-branch", branch]),
        repo,
        _COMMAND_TIMEOUT,
    )
    return completed.returncode == 0, completed.returncode


def select_candidate(
    repo: pathlib.Path,
    *,
    fetch: bool = True,
    run: CommandRunner = _default_run,
    check_versions: bool = True,
) -> CandidateResult:
    """追跡系統の検収済み公開候補の完全OIDを選び、現行配布物より新しいかを返す。  pyfltr: allow-comment"""
    up = run(["git", "rev-parse", "--abbrev-ref", "@{upstream}"], repo, _COMMAND_TIMEOUT)
    if up.returncode != 0:
        detail = (up.stderr or up.stdout).strip() or "upstream未設定"
        return CandidateResult("error", reason=f"追跡refを確認できない: {detail}")
    upstream = up.stdout.strip()
    remote_name, _, branch = upstream.partition("/")
    if not remote_name or not branch:
        return CandidateResult("error", reason=f"追跡refの形式が不正: {upstream}")
    if fetch:
        fetched = run(["git", "fetch", remote_name, branch], repo, _COMMAND_TIMEOUT)
        if fetched.returncode != 0:
            detail = (fetched.stderr or fetched.stdout).strip() or f"終了コード{fetched.returncode}"
            return CandidateResult("error", branch=branch, reason=f"git fetchに失敗: {detail}")

    if branch == "develop":
        slug = _github_repo_slug(repo, run)
        if not slug:
            return CandidateResult("error", branch=branch, reason="originからGitHubリポジトリを特定できない")
        candidate, reason = _select_develop_candidate(repo, slug, upstream, run)
    elif branch == "master":
        candidate, reason = _select_master_candidate(repo, upstream, run)
    else:
        return CandidateResult("no_candidate", branch=branch, reason=f"自動更新の対象外の系統: {branch}")

    if candidate is None:
        return CandidateResult("no_candidate", branch=branch, reason=reason)
    if check_versions:
        up_to_date, _code = _versions_up_to_date(repo, candidate, branch, run)
        if up_to_date:
            return CandidateResult(
                "up_to_date", candidate=candidate, branch=branch, reason="現行の配布物は公開候補に一致している"
            )
    return CandidateResult("update", candidate=candidate, branch=branch)


def update_command() -> str | None:
    name = "update-dotfiles.cmd" if os.name == "nt" else "update-dotfiles"
    return shutil.which(name) or shutil.which("update-dotfiles")


def apply_update(
    repo: pathlib.Path,
    *,
    attempted: set[str],
    run: CommandRunner = _default_run,
    command: str | None = None,
) -> UpdateResult:
    """検収済みの新しい公開候補があれば`update-dotfiles --published-head <候補>`を1回実行する。  pyfltr: allow-comment"""
    selected = select_candidate(repo, fetch=True, run=run, check_versions=True)
    if selected.status == "up_to_date":
        return UpdateResult("up_to_date", candidate=selected.candidate, branch=selected.branch, reason=selected.reason)
    if selected.status != "update" or selected.candidate is None or selected.branch is None:
        return UpdateResult("no_candidate", branch=selected.branch, reason=selected.reason or "公開候補なし")
    if selected.candidate in attempted:
        return UpdateResult(
            "failed",
            candidate=selected.candidate,
            branch=selected.branch,
            reason=f"候補{selected.candidate[:12]}は既に更新を試行済みのため再実行しない",
        )
    executable = command or update_command()
    if not executable:
        return UpdateResult(
            "failed",
            candidate=selected.candidate,
            branch=selected.branch,
            reason="update-dotfilesコマンドが見つからない",
        )
    updated = run([executable, "--published-head", selected.candidate], repo, _UPDATE_TIMEOUT)
    versions_ok, versions_code = _versions_up_to_date(repo, selected.candidate, selected.branch, run)
    if updated.returncode != 0:
        detail = (updated.stderr or updated.stdout).strip().splitlines()
        summary = detail[-1] if detail else f"終了コード{updated.returncode}"
        return UpdateResult(
            "failed",
            candidate=selected.candidate,
            branch=selected.branch,
            reason=f"update-dotfilesが終了{updated.returncode}で失敗（{summary}、atk serve versions終了{versions_code}）",
            exit_code=updated.returncode,
            versions_exit_code=versions_code,
        )
    return UpdateResult(
        "updated",
        candidate=selected.candidate,
        branch=selected.branch,
        reason=(
            f"候補{selected.candidate[:12]}へ更新した"
            f"（update-dotfiles終了0、atk serve versions終了{versions_code}{'・一致' if versions_ok else ''}）"
        ),
        exit_code=0,
        versions_exit_code=versions_code,
    )
