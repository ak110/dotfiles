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

_LINT_JOB = "python-lint-other (3.15)"
_BROWSER_SHARDS = tuple(f"browser-e2e ({shard}/3)" for shard in range(1, 4))
_ROOT_PYTEST_SHARDS = ("pytest (3.15, 1/2)", "pytest (3.15, 2/2)")
_TOOLKIT_PYTEST_SHARDS = tuple(f"pytest-toolkit (3.15, {shard}/5)" for shard in range(1, 6))
_WINDOWS_CODEX_CHECK = "test-windows (codex, atk-launcher)"
# 結果をまとめるだけのjob。PRとrelease branchのpushだけで動き、統合候補では飛ばされる。  pyfltr: allow-comment
_RESULT_CHECKS = frozenset({"test-windows", "browser-e2e", "python-lint (3.15)", "pytest (3.15)", "pytest-toolkit (3.15)"})
# GitHubは、job-levelの条件で飛ばしたjobの表示名を評価せず、式のまま返す。  pyfltr: allow-comment
_SKIPPED_RESULT_CHECKS = frozenset(
    f"needs.common-ci-owner.outputs.owns == 'false' && '{name} (non-owner)' || '{name}'" for name in _RESULT_CHECKS
)
_COMMON_CHECKS = frozenset(
    {
        "common-ci-owner",
        *_RESULT_CHECKS,
        "test-linux",
        "skipped-tests",
        "test-windows (tests, 1/2)",
        "test-windows (tests, 2/2)",
        _WINDOWS_CODEX_CHECK,
        "test-windows (install)",
        "update-dotfiles-upgrade (windows)",
        *_BROWSER_SHARDS,
        "rust-lint",
        _LINT_JOB,
        *_ROOT_PYTEST_SHARDS,
        *_TOOLKIT_PYTEST_SHARDS,
    }
)

_MASTER_ONLY_SKIPPED = frozenset({"plugin-version"})
_STATUSLINE_VERSION_CHECK = "statusline-version"
_COMPARE_BASE_STEP = re.compile(r"共通CI比較元: ([0-9a-f]{40}) \(attempt (\d+)\)")
_COMPARE_BASE_STEP_PREFIX = "共通CI比較元: "
# 変更に当たる時だけ動くjob。動かない時はskippedになる。  pyfltr: allow-comment
_OPTIONAL_CHECKS = frozenset(
    {
        "interleaving",
        "statusline-build (ubuntu-latest)",
        "statusline-build (windows-latest)",
        "statusline-build (${{ matrix.os }})",
        "atk-launcher-build (ubuntu-latest)",
        "atk-launcher-build (windows-latest)",
        "atk-launcher-build (${{ matrix.os }})",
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


def _candidate_compare_base(steps: list[dict[str, typing.Any]], attempt: int) -> str | None:
    """比較元に依存する検査が全て成功していれば、記録された比較元を返す。  pyfltr: allow-comment"""
    succeeded = {step["name"] for step in steps if step["conclusion"] == "success"}
    markers = [step["name"] for step in steps if step["name"].startswith(_COMPARE_BASE_STEP_PREFIX)]
    if len(markers) != 1 or not {markers[0], "Python 3.15 pytest以外の検査", "性能回帰の旧版対照と基点比較"} <= succeeded:
        return None
    match = _COMPARE_BASE_STEP.fullmatch(markers[0])
    return match[1] if match is not None and int(match[2]) == attempt else None


def _has_required_checks(jobs: typing.Iterable[dict[str, typing.Any]], *, release: bool) -> bool:
    required = _COMMON_CHECKS | {_STATUSLINE_VERSION_CHECK} if release else _COMMON_CHECKS - _RESULT_CHECKS
    expected_skips = (
        _MASTER_ONLY_SKIPPED if release else _MASTER_ONLY_SKIPPED | _SKIPPED_RESULT_CHECKS | {_STATUSLINE_VERSION_CHECK}
    )
    seen = set()
    checks = set()
    selected_steps = {
        **dict.fromkeys(_BROWSER_SHARDS, {"ブラウザーE2Eの実行"}),
        **dict.fromkeys(_ROOT_PYTEST_SHARDS, {"Python 3.15 pytest 直下"}),
        "test-linux": {"Linuxの旧版更新と新規導入"},
        "rust-lint": {"Rust検証の実行", "atk-launcherの検証"},
        _WINDOWS_CODEX_CHECK: {"atk-launcherの検証"},
    }
    if not release:
        selected_steps.update(dict.fromkeys(_TOOLKIT_PYTEST_SHARDS, {"Python 3.15 pytest toolkit"}))
    for job in jobs:
        name = job["name"]
        if name in seen or job["status"] != "completed":
            return False
        seen.add(name)
        if name in expected_skips or name in _OPTIONAL_CHECKS:
            allowed = {"skipped", "success"} if name in _OPTIONAL_CHECKS else {"skipped"}
            if job["conclusion"] not in allowed:
                return False
            continue
        if name not in (required | _RETIRED_RELEASE_CHECKS) or job["conclusion"] != "success":
            return False
        if steps := selected_steps.get(name):
            succeeded = {item["name"] for item in job["steps"] if item["conclusion"] == "success"}
            if not steps <= succeeded:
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


def _successful_runs(
    repository: str, sha: str, branch_prefix: str
) -> typing.Iterator[tuple[dict[str, typing.Any], list[dict[str, typing.Any]]]]:
    for run in _push_runs(repository, sha, branch_prefix):
        if run["status"] == "completed" and run["conclusion"] == "success":
            path = f"repos/{repository}/actions/runs/{int(run['id'])}/attempts/{int(run['run_attempt'])}/jobs?per_page=100"
            yield run, list(_paginated(path, "jobs"))


def _reusable_release_run(repository: str, sha: str) -> dict[str, typing.Any] | None:
    if (second := _second_parent_for_reuse(sha)) is None:
        return None
    runs = _successful_runs(repository, second, "release/")
    return next((run for run, jobs in runs if _has_required_checks(jobs, release=True)), None)


def _reusable_candidate_run(repository: str, sha: str, base: str) -> tuple[dict[str, typing.Any], bool] | None:
    """再利用できる候補のrunと、その比較元が`base`と同じかを返す。同じrunを優先する。  pyfltr: allow-comment"""
    other = None
    for run, jobs in _successful_runs(repository, sha, "ci-candidate/"):
        if not _has_required_checks(jobs, release=False):
            continue
        lint = next(job for job in jobs if job["name"] == _LINT_JOB)
        recorded = _candidate_compare_base(lint["steps"], int(run["run_attempt"]))
        if recorded == base:
            return run, True
        if recorded is not None and other is None:
            other = run, False
    return other


def main() -> None:
    """GitHub Actionsの環境入力から判定結果を出力する。"""
    owns = True
    # 比較元に依存する検査は、候補が別の比較元で成功した時だけ、このrunでやり直す。  pyfltr: allow-comment
    lint_base = ""
    reason = "このrunが共通CIを所有します。"
    if os.environ["RELEASE_PULL_REQUEST"] == "true":
        owns = False
        reason = "release PR: release branchのpushが共通CIを所有します。release branchのCI結果を確認してください。"
    elif os.environ["GITHUB_EVENT_NAME"] == "push" and (
        os.environ["GITHUB_REF"] in {"refs/heads/master", "refs/heads/develop"}
        or os.environ["GITHUB_REF"].startswith("refs/heads/handoff/")
    ):
        try:
            repository, sha = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
            if os.environ["GITHUB_REF"].startswith("refs/heads/handoff/"):
                # 渡した変更は、列の担当がまとめた候補でもう一度確かめる。比較元の違いは見ない。  # pyfltr: allow-comment
                if (found := _reusable_candidate_run(repository, sha, "")) is not None:
                    owns = False
                    reason = f"同じ内容を全体検証済み: 引き渡し前のCI {found[0]['html_url']} を再利用する。"
            elif os.environ["GITHUB_REF"] == "refs/heads/master":
                if (run := _reusable_release_run(repository, sha)) is not None:
                    owns = False
                    reason = f"同じ内容を全体検証済み: release branchのCI {run['html_url']} を再利用する。"
            else:
                base = ci_scope.compare_base("push", sha)
                valid = re.fullmatch(r"[0-9a-f]{40}", base) and base.strip("0")
                if valid and (found := _reusable_candidate_run(repository, sha, base)) is not None:
                    run, same_base = found
                    owns = False
                    reason = f"同じ内容を全体検証済み: 統合候補のCI {run['html_url']} を再利用する。"
                    if not same_base:
                        lint_base = base
                        reason += f"候補の比較元が違うため、比較元に依存する検査だけを{base}と比べてやり直す。"
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            print(f"他のCIの成功を確認できないため、このrunで共通検証を実行する: {type(error).__name__}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        lint = str(owns or bool(lint_base)).lower()
        output.write(f"owns={str(owns).lower()}\nreason={reason}\nlint={lint}\nlint_base={lint_base}\n")


if __name__ == "__main__":
    main()
