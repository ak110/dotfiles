import json
import os
import re
import subprocess
import typing
import urllib.error
import urllib.parse
import urllib.request

import ci_scope
from check_rejection import Check

_BROWSER_SHARDS = tuple(f"browser-e2e ({shard}/3)" for shard in range(1, 4))
_ROOT_PYTEST_SHARDS = ("pytest (3.15, 1/2)", "pytest (3.15, 2/2)")
_TOOLKIT_PYTEST_SHARDS = tuple(f"pytest-toolkit (3.15, {shard}/8)" for shard in range(1, 9))
_LINUX_CHECKS = frozenset({"test-linux (upgrade)", "test-linux (install)"})
# 結果をまとめるだけのjob。PRとrelease branchのpushだけで動き、統合候補では飛ばされる。  pyfltr: allow-comment
_RESULT_CHECKS = frozenset(
    {"test-linux", "test-windows", "browser-e2e", "python-lint (3.15)", "pytest (3.15)", "pytest-toolkit (3.15)"}
)
# GitHubは、job-levelの条件で飛ばしたjobの表示名を評価せず、式のまま返す。  pyfltr: allow-comment
_SKIPPED_RESULT_CHECKS = frozenset(
    f"needs.common-ci-owner.outputs.owns == 'false' && '{name} (non-owner)' || '{name}'" for name in _RESULT_CHECKS
)
_COMMON_CHECKS = frozenset(
    {
        "common-ci-owner",
        *_RESULT_CHECKS,
        *_LINUX_CHECKS,
        "test-windows (tests)",
        "test-windows (codex)",
        "test-windows (install)",
        "update-dotfiles-upgrade (windows)",
        *_BROWSER_SHARDS,
        "rust-lint",
        "atk-launcher-build (ubuntu-latest)",
        "atk-launcher-build (windows-latest)",
        "python-lint-other (3.15)",
        *_ROOT_PYTEST_SHARDS,
        *_TOOLKIT_PYTEST_SHARDS,
    }
)

_MASTER_ONLY_SKIPPED = frozenset({"plugin-version"})
_STATUSLINE_VERSION_CHECK = "statusline-version"
_COMPARE_BASE_STEP_PREFIX = "共通CI比較元: "
_RELEASE_OPTIONAL_BUILDS = frozenset(
    {
        "statusline-build (ubuntu-latest)",
        "statusline-build (windows-latest)",
        "statusline-build (${{ matrix.os }})",
    }
)
_RETIRED_RELEASE_CHECKS = frozenset({"pylint (3.15) (cross-module)"})


def _paginated(path: str, key: str) -> typing.Iterator[dict[str, typing.Any]]:
    api = os.environ["GITHUB_API_URL"].rstrip("/")
    url = f"{api}/{path}"
    while url:
        if not url.startswith(f"{api}/"):
            raise ValueError(Check.AUTHORITY.explain("CIの次ページのURLがGitHub APIの外を指している"))
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            yield from json.load(response)[key]
            links = urllib.request.parse_http_list(response.headers.get("Link", ""))
        url = next((link.split(">", 1)[0].lstrip("<") for link in links if 'rel="next"' in link), "")


def _second_parent_for_reuse(sha: str) -> str | None:
    def git(*arguments: str) -> str:
        return subprocess.check_output(["git", *arguments], text=True, encoding="utf-8").strip()

    parents = git("rev-list", "--parents", "-n", "1", sha).split()
    if len(parents) != 3:
        return None
    _, first, second = parents
    relation = subprocess.run(["git", "merge-base", "--is-ancestor", first, second], check=False)
    if relation.returncode != 0:
        return None
    return second if git("rev-parse", f"{sha}^{{tree}}") == git("rev-parse", f"{second}^{{tree}}") else None


def _has_candidate_lint_evidence(steps: list[dict[str, typing.Any]], compare_marker: str) -> bool:
    markers = [step for step in steps if step["name"].startswith(_COMPARE_BASE_STEP_PREFIX)]
    return (
        len(markers) == 1
        and markers[0]["name"] == compare_marker
        and markers[0]["conclusion"] == "success"
        and {"Python 3.15 pytest以外の検査", "性能回帰の旧版対照と基点比較"}
        <= {step["name"] for step in steps if step["conclusion"] == "success"}
    )


def _has_required_checks(
    jobs: typing.Iterable[dict[str, typing.Any]], *, compare_marker: str | None, attempt_started_at: str = ""
) -> bool:
    release = compare_marker is None
    required = _COMMON_CHECKS | {_STATUSLINE_VERSION_CHECK} if release else _COMMON_CHECKS - _RESULT_CHECKS
    expected_skips = (
        _MASTER_ONLY_SKIPPED if release else _MASTER_ONLY_SKIPPED | _SKIPPED_RESULT_CHECKS | {_STATUSLINE_VERSION_CHECK}
    )
    seen = set()
    checks = set()
    selected_steps = {
        **dict.fromkeys(_BROWSER_SHARDS, "ブラウザーE2Eの実行"),
        **dict.fromkeys(_ROOT_PYTEST_SHARDS, "Python 3.15 pytest 直下"),
        "test-linux (upgrade)": "Linuxの旧版更新",
        "test-linux (install)": "Linuxの新規導入と結果確認",
        "rust-lint": "Rust検証の実行",
    }
    if not release:
        selected_steps.update(dict.fromkeys(_TOOLKIT_PYTEST_SHARDS, "Python 3.15 pytest toolkit"))
    for job in jobs:
        name = job["name"]
        if name in seen or job["status"] != "completed":
            return False
        seen.add(name)
        if name in expected_skips or name in _RELEASE_OPTIONAL_BUILDS:
            allowed = {"skipped", "success"} if name in _RELEASE_OPTIONAL_BUILDS else {"skipped"}
            if job["conclusion"] not in allowed:
                return False
            continue
        if name not in (required | _RETIRED_RELEASE_CHECKS) or job["conclusion"] != "success":
            return False
        if (
            compare_marker is not None
            and name == "python-lint-other (3.15)"
            and not _has_candidate_lint_evidence(job["steps"], compare_marker)
        ):
            return False
        # 失敗したjobだけの再実行では、前の試行の結果が元の開始時刻のまま一覧に残る。  pyfltr: allow-comment
        # release branchではtest-linuxが確かめるこの条件を、集約を飛ばす候補ではここで確かめる。  pyfltr: allow-comment
        if not release and name in _LINUX_CHECKS and job["started_at"] < attempt_started_at:
            return False
        if (step := selected_steps.get(name)) is not None and not any(
            item["name"] == step and item["conclusion"] == "success" for item in job["steps"]
        ):
            return False
        if name in required:
            checks.add(name)
    return checks == required


def _push_runs(repository: str, sha: str, branch_prefix: str) -> typing.Iterator[dict[str, typing.Any]]:
    query = urllib.parse.urlencode({"event": "push", "head_sha": sha, "per_page": 100})
    yield from (
        run
        for run in _paginated(f"repos/{repository}/actions/workflows/ci.yaml/runs?{query}", "workflow_runs")
        if run["head_sha"] == sha
        and str(run["head_branch"]).startswith(branch_prefix)
        and run["event"] == "push"
        and run["head_repository"]["full_name"] == repository
    )


def _reusable_run(repository: str, sha: str, *, candidate_base: str | None = None) -> dict[str, typing.Any] | None:
    branch_prefix = "release/" if candidate_base is None else "ci-candidate/"
    for run in _push_runs(repository, sha, branch_prefix):
        if run["status"] != "completed" or run["conclusion"] != "success":
            continue
        run_id, attempt = int(run["id"]), int(run["run_attempt"])
        jobs = _paginated(f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", "jobs")
        if candidate_base is None:
            complete = _has_required_checks(jobs, compare_marker=None)
        else:
            marker = f"{_COMPARE_BASE_STEP_PREFIX}{candidate_base} (attempt {attempt})"
            complete = _has_required_checks(jobs, compare_marker=marker, attempt_started_at=run["run_started_at"])
        if complete:
            return run
    return None


def _reusable_release_run(repository: str, sha: str) -> dict[str, typing.Any] | None:
    if (second := _second_parent_for_reuse(sha)) is None:
        return None
    return _reusable_run(repository, second)


def _reusable_candidate_run(repository: str, sha: str) -> dict[str, typing.Any] | None:
    base = ci_scope.compare_base("push", sha)
    if not re.fullmatch(r"[0-9a-f]{40}", base) or not base.strip("0"):
        return None
    return _reusable_run(repository, sha, candidate_base=base)


def main() -> None:
    """GitHub Actionsの環境入力から判定結果を出力する。"""
    owns = True
    reason = "このrunが共通CIを所有します。"
    if os.environ["RELEASE_PULL_REQUEST"] == "true":
        owns = False
        reason = "release PR: release branchのpushが共通CIを所有します。release branchのCI結果を確認してください。"
    elif os.environ["GITHUB_EVENT_NAME"] == "push" and os.environ["GITHUB_REF"] in {"refs/heads/master", "refs/heads/develop"}:
        try:
            repository, sha = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
            if os.environ["GITHUB_REF"] == "refs/heads/master":
                run, source = _reusable_release_run(repository, sha), "release branch"
            else:
                run, source = _reusable_candidate_run(repository, sha), "統合候補"
            if run is not None:
                owns = False
                reason = f"同じ内容を全体検証済み: {source}のCI {run['html_url']} を再利用する。"
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            print(f"他のCIの成功を確認できないため、このrunで共通検証を実行する: {type(error).__name__}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"owns={str(owns).lower()}\nreason={reason}\n")


if __name__ == "__main__":
    main()
