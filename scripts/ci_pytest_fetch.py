"""作業ブランチCI向けに、直近のdevelopのpush CI成果物から全分割のtestscope記録を取得してまとめる。  pyfltr: allow-comment

Actionsキャッシュの10GB上限による追い出しと、分割ごとの照合による大量の未記録扱いを避けるため、
developのCI成果物（`pytest-*-testscope-<i>-of-<n>`）の全分割を取得して`.testscope`へ統合する。
取得や統合に失敗した場合は`.testscope`を残さずに終了0を返し、後続の`ci_pytest_impact.sh`で安全側（全件実行）へ倒す。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any

import testscope_merge
from check_rejection import Check

_API_BASE = "https://api.github.com"
_RUN_SEARCH_LIMIT = 30
_REQUEST_TIMEOUT = 60
_REQUIRED_FILES = ("map.json", "boundary.json", "modes.json")


class _StripAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """成果物ダウンロードの302リダイレクト先へGitHubトークンを送らないリダイレクト処理。  pyfltr: allow-comment"""

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        if urllib.parse.urlsplit(req.full_url).netloc != urllib.parse.urlsplit(newurl).netloc:
            redirected.remove_header("Authorization")
        return redirected


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_StripAuthOnCrossHostRedirect())


def _headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "dotfiles-ci-pytest-fetch",
    }


def _get_json(url: str, token: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers=_headers(token))
    with _opener().open(request, timeout=_REQUEST_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def _download_bytes(url: str, token: str) -> bytes:
    request = urllib.request.Request(url, headers=_headers(token))
    with _opener().open(request, timeout=_REQUEST_TIMEOUT) as response:
        return response.read()


def find_complete_artifacts(
    repository: str, job: str, token: str, *, api_base: str = _API_BASE
) -> tuple[int, str, dict[str, str]] | None:
    """対象ジョブの全分割の期限内成果物がそろう最新のdevelop push CIの情報を返す。  pyfltr: allow-comment"""
    shards = testscope_merge.job_shards(job)
    expected = {shard.artifact for shard in shards}
    runs_url = (
        f"{api_base}/repos/{repository}/actions/workflows/ci.yaml/runs"
        f"?branch=develop&event=push&status=completed&per_page={_RUN_SEARCH_LIMIT}"
    )
    runs = _get_json(runs_url, token).get("workflow_runs", [])
    for run in runs:
        run_id = run.get("id")
        head_sha = str(run.get("head_sha") or "")
        if not isinstance(run_id, int):
            continue
        artifacts_url = f"{api_base}/repos/{repository}/actions/runs/{run_id}/artifacts?per_page=100"
        items = _get_json(artifacts_url, token).get("artifacts", [])
        urls = {
            item["name"]: item["archive_download_url"]
            for item in items
            if not item.get("expired") and item.get("name") in expected and item.get("archive_download_url")
        }
        if expected <= urls.keys():
            return run_id, head_sha, urls
    return None


def fetch_and_merge(
    repository: str, job: str, token: str, destination: pathlib.Path, *, api_base: str = _API_BASE
) -> tuple[int, str] | None:
    """全分割の成果物を取得・展開して統合する。成功時は(run_id, head_sha)、不可時はNoneを返す。  pyfltr: allow-comment"""
    shards = testscope_merge.job_shards(job)
    found = find_complete_artifacts(repository, job, token, api_base=api_base)
    if found is None:
        return None
    run_id, head_sha, urls = found
    with tempfile.TemporaryDirectory(prefix="ci-pytest-fetch-") as work:
        work_path = pathlib.Path(work)
        directories: list[pathlib.Path] = []
        for shard in shards:
            raw = _download_bytes(urls[shard.artifact], token)
            shard_dir = work_path / shard.artifact
            shard_dir.mkdir(parents=True)
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                for member in archive.namelist():
                    if pathlib.PurePosixPath(member).name in _REQUIRED_FILES:
                        target = shard_dir / pathlib.PurePosixPath(member).name
                        target.write_bytes(archive.read(member))
            if not all((shard_dir / name).is_file() for name in _REQUIRED_FILES):
                raise ValueError(Check.MISTAKE.explain(f"{shard.artifact}に必要な記録ファイルが欠けている"))
            directories.append(shard_dir)
        staged = work_path / "merged"
        testscope_merge.merge_records(directories, staged)
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(staged, destination)
    return run_id, head_sha


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("job", choices=testscope_merge.JOBS)
    parser.add_argument("--output", type=pathlib.Path, default=pathlib.Path(".testscope"))
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repository:
        print("testscope取得を省略: GITHUB_TOKENまたはGITHUB_REPOSITORYが未設定（全件実行へフォールバック）", file=sys.stderr)
        return 0
    try:
        result = fetch_and_merge(repository, args.job, token, args.output)
    except (OSError, ValueError, KeyError, TypeError, IndexError, urllib.error.URLError, zipfile.BadZipFile) as error:
        if args.output.exists():
            shutil.rmtree(args.output)
        print(f"testscope取得に失敗（全件実行へフォールバック）: {error}", file=sys.stderr)
        return 0
    if result is None:
        print(
            f"testscope取得: develop直近{_RUN_SEARCH_LIMIT}件に{args.job}の全分割成果物が無い（全件実行へフォールバック）",
            file=sys.stderr,
        )
        return 0
    run_id, head_sha = result
    print(f"testscope取得: {args.job}の全分割成果物をdevelop CI run {run_id}（{head_sha[:10]}）から統合した", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
