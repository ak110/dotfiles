import http.client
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

_OWNER_JOB = "common-ci-owner"
_COMMON_CHECKS_PREFIX = "common-checks / "
_ALL_CHECKS_STEP_PREFIX = "全部の検査を実行する。飛ばすjob:"
_PLUGIN_VERSION_CHECK = "plugin-version"
_COMPARE_BASE_STEP = re.compile(r"共通CI比較元: ([0-9a-f]{40}) \(attempt (\d+)\)")
_COMPARE_BASE_STEP_PREFIX = "共通CI比較元: "
LOOKUP_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    subprocess.SubprocessError,
    # 応答の途中で通信が切れると、`OSError`ではない`IncompleteRead`になる。 pyfltr: allow-comment(外部制約)
    http.client.HTTPException,
)


_VERSION_FILE = re.compile(
    r"\.claude-plugin/marketplace\.json|agent-(?:basics|toolkit)/(?:\.(?:claude|codex)-plugin/)?plugin\.json"
)
_VERSION_CHANGE = re.compile(r'diff --git .*|(?:---|\+\+\+) [ab]/.*|[-+]\s*"version": "\d+\.\d+\.\d+",?')


def _paginated(path: str, key: str) -> typing.Iterator[dict[str, typing.Any]]:
    # マージキュー担当のホストでは、CIが渡す値がないため、`gh`の認証を使う。 pyfltr: allow-comment(外部制約)
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    token = os.environ.get("GH_TOKEN") or subprocess.check_output(["gh", "auth", "token"], text=True).strip()
    url = f"{api}/{path}"
    count = total = 0
    while url:
        if not url.startswith(f"{api}/"):
            raise ValueError(Check.AUTHORITY.explain("CIの次ページのURLがGitHub APIの外を指している"))
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            page = json.load(response)
            count += len(page[key])
            total = page["total_count"]
            yield from page[key]
            links = urllib.request.parse_http_list(response.headers.get("Link", ""))
        url = next((link.split(">", 1)[0].lstrip("<") for link in links if 'rel="next"' in link), "")
    if count != total:
        raise ValueError(f"{key}の一覧の一部を取得できない（{total}件のうち{count}件）")


def _git(*arguments: str, env: dict[str, str] | None = None) -> str:
    return subprocess.check_output(["git", *arguments], text=True, encoding="utf-8", env=env).strip()


def _merge_parents(sha: str) -> tuple[str, str] | None:
    parents = _git("rev-list", "--parents", "-n", "1", sha).split()[1:]
    return (parents[0], parents[1]) if len(parents) == 2 else None


def _second_parent_for_reuse(sha: str) -> str | None:
    if (parents := _merge_parents(sha)) is None:
        return None
    first, second = parents
    relation = subprocess.run(["git", "merge-base", "--is-ancestor", first, second], check=False)
    if relation.returncode != 0:
        return None
    return second if _git("rev-parse", f"{sha}^{{tree}}") == _git("rev-parse", f"{second}^{{tree}}") else None


def _version_changes(base: str, head: str) -> list[str] | None:
    """差分が配布プラグインのバージョンの値だけなら、その行を返す。

    CIのチェックアウトは過去のファイルの中身を持たないため、対象のファイルに限定してから、この比較の分だけ取り寄せる。
    pyfltr: allow-comment(外部制約)
    """
    names = _git("diff", "--name-only", "--no-renames", base, head).splitlines()
    if not names or not all(_VERSION_FILE.fullmatch(name) for name in names):
        return None
    fetching = {key: value for key, value in os.environ.items() if key != "GIT_NO_LAZY_FETCH"}
    options = ("--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--unified=0")
    patch = _git("diff", *options, "--src-prefix=a/", "--dst-prefix=b/", base, head, env=fetching).splitlines()
    changes = [line for line in patch if not line.startswith(("index ", "@@ "))]
    return changes if all(_VERSION_CHANGE.fullmatch(line) for line in changes) else None


def _candidate_compare_base(jobs: list[dict[str, typing.Any]], attempt: int) -> str | None:
    markers = [(job, step) for job in jobs for step in job["steps"] if step["name"].startswith(_COMPARE_BASE_STEP_PREFIX)]
    if len(markers) != 1 or {part["conclusion"] for part in markers[0]} != {"success"}:
        return None
    match = _COMPARE_BASE_STEP.fullmatch(markers[0][1]["name"])
    # 落ちたジョブだけを動かし直したrunでは、成功済みのジョブの名前に前の試行の番号が残る。 pyfltr: allow-comment(外部制約)
    return match[1] if match is not None and int(match[2]) <= attempt else None


def _ran_all_checks(jobs: list[dict[str, typing.Any]], *, release: bool) -> bool:
    """省いた検査がないことと飛ばすジョブは、範囲を決めるジョブが同じrunに残した名前で確かめ、検査の一覧はここに持たない。
    宣言と違う`skipped`と、宣言した名前の欠落は、どちらも検査の不足として扱う。 pyfltr: allow-comment(判断の理由)
    """
    if any(job["status"] != "completed" or job["conclusion"] not in {"success", "skipped"} for job in jobs):
        return False
    scopes = [
        step
        for job in jobs
        if job["name"] == _OWNER_JOB
        for step in job["steps"]
        if step["name"].startswith(_ALL_CHECKS_STEP_PREFIX)
    ]
    if len(scopes) != 1 or scopes[0]["conclusion"] != "success":
        return False
    declared = set(scopes[0]["name"].removeprefix(_ALL_CHECKS_STEP_PREFIX).split())
    checks = {
        job["name"].removeprefix(_COMMON_CHECKS_PREFIX): job for job in jobs if job["name"].startswith(_COMMON_CHECKS_PREFIX)
    }
    skipped = {name for name, job in checks.items() if job["conclusion"] == "skipped"}
    if skipped != declared or skipped == checks.keys():
        return False
    versions = [job["conclusion"] for job in jobs if job["name"] == _PLUGIN_VERSION_CHECK]
    return not release or versions == ["success"]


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
    return next((run for run, jobs in runs if _ran_all_checks(jobs, release=True)), None)


def _reusable_candidate_run(repository: str, sha: str, base: str) -> tuple[dict[str, typing.Any], bool] | None:
    other = None
    for run, jobs in _successful_runs(repository, sha, "ci-candidate/"):
        if not _ran_all_checks(jobs, release=False):
            continue
        recorded = _candidate_compare_base(jobs, int(run["run_attempt"]))
        if recorded == base:
            return run, True
        if recorded is not None and other is None:
            other = run, False
    return other


def reusable_lane_run(repository: str, sha: str, base: str) -> dict[str, typing.Any] | None:
    if (parents := _merge_parents(sha)) is None or parents[0] != base:
        return None
    if (lane := _second_parent_for_reuse(sha)) is None:
        return None
    found = _reusable_candidate_run(repository, lane, base)
    return found[0] if found is not None and found[1] else None


def _reusable_returned_release_run(repository: str, sha: str) -> dict[str, typing.Any] | None:
    """リリースブランチの内容のまま`develop`へ戻したなら、取り込む前の`develop`のCIの種類は結果に関わらない。
    pyfltr: allow-comment(判断の理由)
    """
    if (parents := _merge_parents(sha)) is None:
        return None
    if _git("rev-parse", f"{sha}^{{tree}}") != _git("rev-parse", f"{parents[1]}^{{tree}}"):
        return None
    return _reusable_release_run(repository, parents[1])


def _reusable_release_merge_runs(repository: str, sha: str) -> tuple[dict[str, typing.Any], dict[str, typing.Any]] | None:
    """取り込みの結果そのものは検証していないため、検証済みの2つの内容の違いがバージョンの値だけの時に限定する。
    pyfltr: allow-comment(判断の理由)
    """
    if (parents := _merge_parents(sha)) is None:
        return None
    first, second = parents
    merged = _version_changes(first, sha)
    if merged is None or merged != _version_changes(_git("merge-base", first, second), second):
        return None
    develop = next(
        ((run, jobs) for run, jobs in _successful_runs(repository, first, "develop") if run["head_branch"] == "develop"), None
    )
    if develop is None:
        return None
    run, jobs = develop
    if (
        not _ran_all_checks(jobs, release=False)
        and not any(
            _ran_all_checks(candidate, release=False) for _, candidate in _successful_runs(repository, first, "ci-candidate/")
        )
        and _reusable_carried_run(repository, first) is None
    ):
        return None
    # `develop`へ取り込むのは`master`のマージコミットで、検証したリリースブランチの先端はその第二親である。
    # pyfltr: allow-comment(判断の理由)
    release = _reusable_release_run(repository, second)
    return None if release is None else (run, release)


def _reusable_carried_run(repository: str, sha: str) -> tuple[dict[str, typing.Any], bool] | None:
    """マージキューは、検証の間にリリースの採番だけが`develop`へ戻ると、検証済みの候補とその採番を合わせて入れる。
    pyfltr: allow-comment(判断の理由)
    """
    if (parents := _merge_parents(sha)) is None:
        return None
    tip, candidate = parents
    base = _git("merge-base", tip, candidate)
    if _git("rev-parse", f"{sha}^{{tree}}") != _git("rev-parse", f"{candidate}^{{tree}}"):
        carried = _version_changes(base, tip)
        if carried is None or carried != _version_changes(candidate, sha):
            return None
        if (released := _merge_parents(tip)) is None:
            return None
        if carried != _version_changes(_git("merge-base", *released), released[1]):
            return None
        if _reusable_release_run(repository, released[1]) is None:
            return None
    if (found := _reusable_candidate_run(repository, candidate, base)) is not None:
        return found
    # 候補自体がレーンの合格で検証を終えていれば、候補のrunはない。 pyfltr: allow-comment(判断の理由)
    lane = reusable_lane_run(repository, candidate, base)
    return None if lane is None else (lane, True)


def main() -> None:
    owns = True
    lint_base = ""
    reason = "このrunが共通CIを所有します。"
    if os.environ["RELEASE_PULL_REQUEST"] == "true":
        owns = False
        reason = "リリースPR: リリースブランチのプッシュが共通CIを所有します。リリースブランチのCI結果を確認してください。"
    elif os.environ["GITHUB_EVENT_NAME"] == "push" and os.environ["GITHUB_REF"] in {
        "refs/heads/master",
        "refs/heads/develop",
    }:
        try:
            repository, sha = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
            if os.environ["GITHUB_REF"] == "refs/heads/master":
                if (run := _reusable_release_run(repository, sha)) is not None:
                    owns = False
                    reason = f"同じ内容を全体検証済み: リリースブランチのCI {run['html_url']} を再利用する。"
            else:
                base = ci_scope.compare_base("push", sha)
                valid = re.fullmatch(r"[0-9a-f]{40}", base) and base.strip("0")
                if valid and (
                    found := _reusable_candidate_run(repository, sha, base) or _reusable_carried_run(repository, sha)
                ):
                    run, same_base = found
                    owns = False
                    reason = f"同じ内容を全体検証済み: 統合候補のCI {run['html_url']} を再利用する。"
                    if not same_base:
                        lint_base = base
                        reason += f"候補の比較元が違うため、比較元に依存する検査だけを{base}と比べてやり直す。"
                elif (run := _reusable_returned_release_run(repository, sha)) is not None:
                    owns = False
                    reason = f"同じ内容を全体検証済み: リリースブランチのCI {run['html_url']} を再利用する。"
                elif (merged := _reusable_release_merge_runs(repository, sha)) is not None:
                    owns = False
                    reason = (
                        "全体検証済みの2つの内容の違いがバージョンの値だけ: "
                        f"取り込む前のCI {merged[0]['html_url']} とリリースブランチのCI {merged[1]['html_url']} を再利用する。"
                    )
                elif valid and base == os.environ["BEFORE_SHA"] and ci_scope.documents_only(base, sha):
                    owns = False
                    reason = "プッシュ前からの変更が候補のCIを必要としない文書に限られるため、共通CIを省く。"
        except LOOKUP_ERRORS as error:
            print(f"他のCIの成功を確認できないため、このrunで共通検証を実行する: {type(error).__name__}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"owns={str(owns).lower()}\nlint_base={lint_base}\n")
    print(reason)


if __name__ == "__main__":
    main()
