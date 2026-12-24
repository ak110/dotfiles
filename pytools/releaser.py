# PYTHON_ARGCOMPLETE_OK
"""GitHub Actionsのrelease.yamlを安全に起動するreleaserコマンド。

引数として`patch`/`minor`/`major`を渡すと、未コミット検査・デフォルトブランチ確認・
push・CI完了待機を経てrelease.yamlをworkflow_dispatchで起動する。
省略時はヘルプと未リリースコミット一覧を表示する。
"""

import argparse
import collections.abc
import json
import logging
import random
import re
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast
from urllib.parse import urlparse

from agent_toolkit._atk import wait_ci_unrelated
from agent_toolkit._common import network_failures, network_retry
from agent_toolkit._common.process_tree import run_with_timeout
from agent_toolkit._git import stale_lock
lazy import httpx
lazy import yaml

from pytools._internal.cli import enable_completion, setup_logging
from pytools._internal.common import ProcessReclaimError, format_cli_error, process_scope
from pytools._internal.release_publications import PublicationLookupError, PublicationReader, stable_release_tag

logger = logging.getLogger(__name__)

# push直後はGitHub APIへのrun登録に数秒〜十数秒の遅延がある。
# 60秒待っても出現しない場合はブランチフィルター等で対象外と判断してスキップする。
_CI_RUN_APPEAR_TIMEOUT_SEC = 60
_CI_RUN_APPEAR_INTERVAL_SEC = 5

_CI_COMPLETE_TIMEOUT_SEC = 1800
_CI_COMPLETE_INTERVAL_SEC = 15
_GH_READ_ATTEMPTS = 3
_GH_READ_TIMEOUT_SEC = 60
_BUMP_CHOICES = ("patch", "minor", "major")
_RELEASE_WORKFLOW_FILENAME = "release.yaml"
_RELEASE_WORKFLOW_RELATIVE = Path(".github/workflows") / _RELEASE_WORKFLOW_FILENAME
# GitHub Actionsの実行中ステータス。これらが残っている間は完了扱いしない。
_IN_PROGRESS_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})

_ACCEPTABLE_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})


class _ReleaserError(Exception):
    pass


@dataclass(frozen=True)
class _ReleaseTarget:
    host: str
    repository: str
    branch: str
    sha: str

    @property
    def gh_repo(self) -> str:
        return f"{self.host}/{self.repository}"


def main() -> None:
    """GitHub Actionsのリリースワークフローを安全に起動するエントリポイント。"""
    setup_logging(fmt="%(levelname)s: %(message)s")
    parser = _build_parser()
    enable_completion(parser)
    args = parser.parse_args()
    try:
        if args.bump is None:
            _show_unreleased(parser)
        else:
            _run_release_flow(args.bump.upper())
    except _ReleaserError as e:
        logger.error("%s", e)
        sys.exit(1)
    sys.exit(0)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="release.yamlワークフローを安全に起動する。",
    )
    parser.add_argument(
        "bump",
        nargs="?",
        choices=_BUMP_CHOICES,
        help="バージョン番号の更新タイプ。省略時はヘルプと未リリースコミット一覧を表示する。",
    )
    return parser


def _run_release_flow(bump: str) -> None:
    git_root = _get_git_root()
    branch = _ensure_default_branch()
    _ensure_clean_working_tree()
    target = _resolve_release_target(branch)
    _push_to_remote()
    _wait_for_ci(git_root, target)

    workflow_path = git_root / _RELEASE_WORKFLOW_RELATIVE
    if not workflow_path.exists():
        logger.info("%sが見つからないためdispatch起動を省略する。", _RELEASE_WORKFLOW_FILENAME)
        return

    _check_release_workflow(workflow_path)
    run_id = _dispatch_release_workflow(target, bump)
    state = _view_run(target.gh_repo, run_id)
    if state.get("headSha") != target.sha:
        raise _ReleaserError(
            f"release run {run_id} のコミットが一致しません"
            f"（期待: {target.sha}、実際: {state.get('headSha')}）。"
            f"gh run view {run_id} --repo {target.gh_repo} で確認し、確認前に再dispatchしないでください。"
        )
    _watch_run(target.gh_repo, run_id)
    _sync_local_repo()


def _resolve_release_target(branch: str) -> _ReleaseTarget:
    sha = _get_head_sha()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise _ReleaserError("HEADの完全なコミットIDを取得できません。git rev-parse HEADで確認してください。")
    data = _run_gh_json_read(["gh", "repo", "view", "--json=nameWithOwner,url,defaultBranchRef"])
    if not isinstance(data, dict):
        raise _ReleaserError("GitHubリポジトリの情報を取得できません。gh repo viewで確認してください。")
    repository = data.get("nameWithOwner")
    url = data.get("url")
    host = urlparse(url).hostname if isinstance(url, str) else None
    default_ref = data.get("defaultBranchRef")
    if not host or not isinstance(repository, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
        raise _ReleaserError("GitHubリポジトリを特定できません。gh repo viewで確認してください。")
    if not isinstance(default_ref, dict) or default_ref.get("name") != branch:
        raise _ReleaserError(
            f"GitHubのデフォルトブランチとローカルの対象 '{branch}' が一致しません。"
            "gh repo viewとorigin/HEADを確認してください。"
        )
    return _ReleaseTarget(host, repository, branch, sha)


def _run_release_command(args: list[str], *, timeout: float, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    with process_scope(
        args,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as process:
        stdout, stderr = process.communicate(input_text, timeout=timeout)
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def _read_release_history(*args: str) -> str:
    try:
        result = _run_release_command(["git", *args], timeout=30)
    except (subprocess.SubprocessError, OSError) as error:
        raise _ReleaserError(f"履歴を確認できません: {error}") from error
    if result.returncode != 0:
        raise _ReleaserError(f"履歴を確認できません: {format_cli_error(result)}")
    return result.stdout.rstrip("\n")


def _read_pypi_name(commit: str) -> str:
    try:
        result = _run_release_command(["git", "show", "--no-textconv", f"{commit}:pyproject.toml"], timeout=30)
    except (subprocess.SubprocessError, OSError) as error:
        raise PublicationLookupError(f"タグの pyproject.toml を取得できません: {error}") from error
    if result.returncode != 0:
        raise PublicationLookupError(f"タグの pyproject.toml を取得できません: {format_cli_error(result)}")
    try:
        project = tomllib.loads(result.stdout).get("project")
    except tomllib.TOMLDecodeError as error:
        raise PublicationLookupError("タグの pyproject.toml をTOMLとして読めません") from error
    name = project.get("name") if isinstance(project, dict) else None
    if not isinstance(name, str) or not name:
        raise PublicationLookupError("タグの pyproject.toml に [project].name がありません")
    return name


def _publication_repository() -> str:
    try:
        data = _run_gh_json_read(["gh", "repo", "view", "--json=nameWithOwner,url,isPrivate"], attempts=1, timeout=10)
    except (OSError, _ReleaserError) as error:
        raise _ReleaserError(f"公開先を確認できません: {error}") from error
    fields = data if isinstance(data, dict) else {}
    url = fields.get("url")
    name = fields.get("nameWithOwner")
    if (
        not isinstance(url, str)
        or urlparse(url).hostname != "github.com"
        or not isinstance(name, str)
        or not re.fullmatch(r"[\w.-]+/[\w.-]+", name)
        or fields.get("isPrivate") is not False
    ):
        raise _ReleaserError("照会できる公開GitHubリポジトリを特定できません。gh repo viewで対象を確認してください。")
    return name


def _reachable_release_tags(repository: str, head: str) -> list[tuple[str, str]]:
    output = _read_release_history("ls-remote", "--tags", "--", f"https://github.com/{repository}.git")
    tags: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in output.splitlines():
        oid, separator, ref = line.partition("\t")
        if not separator or not re.fullmatch(r"[0-9a-f]{40}", oid) or not ref.startswith("refs/tags/"):
            raise _ReleaserError("公開リポジトリのタグ一覧を確認できません。")
        tag = ref.removeprefix("refs/tags/")
        destination = peeled if tag.endswith("^{}") else tags
        tag = tag.removesuffix("^{}")
        if stable_release_tag(tag):
            destination[tag] = oid
    if not tags:
        return []
    reachable = set(_read_release_history("rev-list", head).splitlines())
    ordered = sorted(tags, key=lambda tag: tuple(map(int, tag[1:].split("."))), reverse=True)
    resolved = [(tag, peeled.get(tag, tags[tag])) for tag in ordered]
    return [(tag, commit) for tag, commit in resolved if commit in reachable]


def _confirmed_release_base(reader: PublicationReader, tags: list[tuple[str, str]]) -> tuple[str, str] | None:
    if not tags:
        reader.confirm_first_release()
        return None
    for tag, commit in tags:
        artifacts = reader.lookup(tag, commit)
        missing = [item.label for item in artifacts if item.present is False]
        unknown = [f"{item.label}（{item.diagnostic}）" for item in artifacts if item.present is None]
        if unknown:
            present = "、".join(item.label for item in artifacts if item.present is True) or "なし"
            absent = "、".join(missing) or "なし"
            print(f"{tag} の公開状態: 確認済み {present}、不足 {absent}、未確認 {'、'.join(unknown)}")
            raise _ReleaserError("リリース要否は未判定です。上の未確認の公開先を読み取りで確認してください。")
        if not missing:
            return tag, commit
        print(f"部分公開 {tag}: 不足 {'、'.join(missing)}")
    return None


def _show_unreleased(parser: argparse.ArgumentParser) -> None:
    parser.print_help()
    if not _is_git_repo():
        return
    print()
    if _read_release_history("rev-parse", "--is-shallow-repository") == "true":
        raise _ReleaserError("浅い履歴では公開済み起点を確定できません。タグと履歴を取得して一覧を取り直してください。")
    head = _read_release_history("rev-parse", "--verify", "HEAD^{commit}")
    repository = _publication_repository()
    tags = _reachable_release_tags(repository, head)
    try:
        with httpx.Client(timeout=5.0) as client:
            base = _confirmed_release_base(PublicationReader(client, repository, read_pypi_name=_read_pypi_name), tags)
    except PublicationLookupError as error:
        raise _ReleaserError(f"リリース要否は未判定です。{error}") from error
    revisions = head if base is None else f"{base[1]}..{head}"
    output = _read_release_history("log", "--oneline", "--decorate", revisions)
    current = _read_release_history("rev-parse", "--verify", "HEAD^{commit}")
    if current != head:
        raise _ReleaserError(f"照会中にHEADが移動しました（{head[:12]} → {current[:12]}）。リリース要否は未判定です。")
    if base is None:
        if not tags:
            print("初回公開: 対象履歴の安定版タグと既存の公開成果物はありません。")
        else:
            print("直近に確認できた公開済みタグ: なし（対象履歴の安定版には不足があります）")
        scope = "全履歴"
    else:
        tag, _ = base
        print(f"直近に確認できた公開済みタグ: {tag}")
        scope = f"{tag}..HEAD"
    print(f"未リリースコミット ({scope}):")
    print(output or "（未リリースコミット無し）")


def _is_git_repo() -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return result.returncode == 0


def _get_git_root() -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise _ReleaserError("gitリポジトリ内で実行してください。")
    return Path(result.stdout.strip())


def _ensure_default_branch() -> str:
    current = _get_current_branch()
    default = _get_default_branch()
    if current != default:
        raise _ReleaserError(f"デフォルトブランチ '{default}' で実行してください（現在: '{current}'）。")
    return default


def _get_current_branch() -> str:
    result = subprocess.run(
        ["git", "branch", "--show-current"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    branch = result.stdout.strip()
    if not branch:
        raise _ReleaserError("HEADが分離されています。デフォルトブランチへチェックアウトしてください。")
    return branch


def _get_default_branch() -> str:
    result = subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise _ReleaserError("origin/HEADを解決できません。`git remote set-head origin --auto`を試してください。")
    name = result.stdout.strip()
    return name.removeprefix("refs/remotes/origin/")


def _ensure_clean_working_tree() -> None:
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    if result.stdout.strip():
        raise _ReleaserError(
            "未コミットまたは追跡外の変更があります。"
            "担当の変更をコミットするか、変更を残したまま別の専用worktreeで再実行してください。"
        )


def _push_to_remote() -> None:
    result = subprocess.run(
        ["git", "rev-list", "@{u}..HEAD", "--count"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise _ReleaserError("上流ブランチが設定されていません。`git push -u origin <branch>`で初回pushを行ってください。")
    count = int(result.stdout.strip() or "0")
    if count == 0:
        logger.info("未プッシュコミットはありません。")
        return
    logger.info("未プッシュコミット%d件をpushする。", count)
    subprocess.run(["git", "push"], check=True)


def _wait_for_ci(git_root: Path, target: _ReleaseTarget) -> None:
    """release.yaml以外のworkflow runが完了するまで待機する。"""
    if not _has_non_release_workflow(git_root):
        logger.info("release.yaml以外のworkflowが無いためCI待機をスキップする。")
        return
    sha = target.sha
    release_name = _get_release_workflow_name(target)

    runs = _wait_for_non_release_runs(target, release_name)
    if runs is None:
        logger.warning(
            "コミット %s に対するCI runが見つかりません。ブランチフィルター等の対象外の可能性があるためCI待機をスキップする。"
            "処理は続行します。gh run list --commit=%sでrunを確認し、CI対象外なら対応不要です。"
            "CIが必要ならworkflowのブランチ・パス条件を修正してください。",
            sha[:7],
            sha,
        )
        return

    final_runs = _wait_for_runs_complete(target, release_name)
    _check_runs_success(final_runs)


def _has_non_release_workflow(git_root: Path) -> bool:
    """`.github/workflows/`にrelease.yaml以外のワークフローファイルが存在するか判定する。"""
    workflows_dir = git_root / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return False
    return any(
        p.is_file() and p.suffix in {".yaml", ".yml"} and p.name != _RELEASE_WORKFLOW_FILENAME for p in workflows_dir.iterdir()
    )


def _get_head_sha() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return result.stdout.strip()


def _get_release_workflow_name(target: _ReleaseTarget) -> str:
    """`release.yaml`ワークフローの`name`をGitHub APIから取得する。

    ワークフローがGitHub側へ未登録の場合はファイル名で代替する
    （workflowName比較で`release.yaml`は使われないため副作用なし）。
    """
    result = subprocess.run(
        [
            "gh",
            "api",
            "-H",
            "Accept: application/vnd.github+json",
            "--hostname",
            target.host,
            f"/repos/{target.repository}/actions/workflows/{_RELEASE_WORKFLOW_FILENAME}",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        return _RELEASE_WORKFLOW_FILENAME
    data = json.loads(result.stdout)
    return str(data.get("name") or _RELEASE_WORKFLOW_FILENAME)


class _WorkflowRun(TypedDict, total=False):
    """`gh run list`の1件。ghが欠いた項目は未設定として扱う。  pyfltr: allow-comment"""

    databaseId: int
    status: str
    conclusion: str
    workflowName: str
    name: str
    event: str


class _RunState(TypedDict, total=False):
    """`gh run view --json=status,conclusion,headSha`の応答。  pyfltr: allow-comment"""

    status: str
    conclusion: str
    headSha: str


def _run_gh_json_read(
    args: list[str],
    *,
    attempts: int = _GH_READ_ATTEMPTS,
    timeout: float = _GH_READ_TIMEOUT_SEC,
    retry_not_found: bool = False,
) -> object:
    if attempts < 1:
        raise ValueError("attemptsは1以上で指定してください。")

    def read(remaining: float) -> subprocess.CompletedProcess[str]:
        result = run_with_timeout(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=min(timeout, remaining),
        )
        result.check_returncode()
        return result

    def retryable(error: Exception) -> bool:
        # pyfltr: allow-comment ghの読取りだけなので、子プロセスの時間切れでも再送してよい。
        if isinstance(error, subprocess.TimeoutExpired):
            return True
        if isinstance(error, subprocess.CalledProcessError):
            stderr = (error.stderr or "").lower()
            if any(marker.lower() in stderr for marker in network_failures.AUTH_FAILURE_MARKERS):
                return False
            if status := re.search(r"\bhttp\s+(\d{3})\b", stderr):
                code = int(status[1])
                return (
                    (retry_not_found and code == 404)
                    or 500 <= code <= 599
                    or code in network_failures.TRANSIENT_HTTP_STATUS_CODES
                )
            # pyfltr: allow-comment 既存のgh読取で復旧できた失敗は、共通の分類を広げずここで扱う。
            if re.search(r"\b(?:timeout|timed out|connection reset|connection refused|temporary failure|eof)\b", stderr):
                return True
        return network_retry.is_transient_error(error)

    try:
        result = network_retry.retry_call(
            read,
            deadline=time.monotonic() + attempts * timeout + 1.5 * (2 ** (attempts - 1) - 1),
            max_retries=attempts - 1,
            retry_if=retryable,
            logger=logger,
        )
    except subprocess.TimeoutExpired as error:
        detail = _subprocess_text(error.stderr) or f"{error.timeout:g}秒でタイムアウトしました。"
    except subprocess.CalledProcessError as error:
        detail = _subprocess_text(error.stderr) or f"終了コード {error.returncode}"
    else:
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            detail = result.stderr.strip() or str(error)
            raise _ReleaserError(
                f"GitHub APIの応答を解析できませんでした: {detail}。"
                "gh auth statusと接続状態を確認し、releaserを再実行してください。"
            ) from None
    raise _ReleaserError(
        f"GitHub APIから情報を取得できませんでした: {detail}。gh auth statusと接続状態を確認し、releaserを再実行してください。"
    )


def _subprocess_text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return (value or "").strip()


def _list_runs_for_commit(
    repo: str,
    sha: str,
    *,
    attempts: int = _GH_READ_ATTEMPTS,
    timeout: float = _GH_READ_TIMEOUT_SEC,
) -> list[_WorkflowRun]:
    data = _run_gh_json_read(
        [
            "gh",
            "run",
            "list",
            f"--repo={repo}",
            f"--commit={sha}",
            "--json=databaseId,status,conclusion,workflowName,name,event",
            "--limit=50",
        ],
        attempts=attempts,
        timeout=timeout,
    )
    if not isinstance(data, list):
        raise _ReleaserError(
            "GitHub APIのrun一覧応答が配列ではありません。gh run listで応答を確認し、releaserを再実行してください。"
        )
    return cast("list[_WorkflowRun]", data)


def _select_ci_runs(runs: list[_WorkflowRun], release_name: str) -> list[_WorkflowRun]:
    """リリース対象のcommitのCIの成否を表すrunを選ぶ。  pyfltr: allow-comment

    定時の監査など、commitのpushと関係なく起動して既定の枝の先端に付くrunは数えない。
    """
    return [
        run
        for run in runs
        if run.get("workflowName") != release_name and run.get("event") not in wait_ci_unrelated.GITHUB_EVENTS
    ]


def _wait_for_non_release_runs(target: _ReleaseTarget, release_name: str) -> list[_WorkflowRun] | None:
    deadline = time.monotonic() + _CI_RUN_APPEAR_TIMEOUT_SEC
    while time.monotonic() < deadline:
        runs = _list_runs_for_commit(target.gh_repo, target.sha)
        non_release = _select_ci_runs(runs, release_name)
        if non_release:
            return non_release
        logger.info("CI runの登録待機中...")
        time.sleep(_CI_RUN_APPEAR_INTERVAL_SEC)
    return None


def _wait_for_runs_complete(target: _ReleaseTarget, release_name: str) -> list[_WorkflowRun]:
    """非release runがすべて完了するまで待機する。"""
    deadline = time.monotonic() + _CI_COMPLETE_TIMEOUT_SEC
    while time.monotonic() < deadline:
        runs = _list_runs_for_commit(target.gh_repo, target.sha)
        non_release = _select_ci_runs(runs, release_name)
        in_progress = [r for r in non_release if r.get("status") in _IN_PROGRESS_STATUSES]
        if not in_progress:
            return non_release
        logger.info("CI完了待機中（進行中%d件）...", len(in_progress))
        time.sleep(_CI_COMPLETE_INTERVAL_SEC)
    raise _ReleaserError(
        f"CI完了待機がタイムアウトしました。"
        f"gh run list --repo={target.gh_repo} --commit={target.sha}でrun IDを取得し、gh run view "
        f"<id>で完了を確認してからreleaserを再実行してください。"
    )


def _check_runs_success(runs: list[_WorkflowRun]) -> None:
    """workflowごとに最新runのconclusionを検査し、失敗があればエラーにする。"""
    latest_by_workflow: dict[str, _WorkflowRun] = {}
    for run in runs:
        name = str(run.get("workflowName") or "")
        existing = latest_by_workflow.get(name)
        existing_id = int(existing.get("databaseId") or 0) if existing else -1
        run_id = int(run.get("databaseId") or 0)
        if run_id > existing_id:
            latest_by_workflow[name] = run
    failed = [
        (name, str(r.get("conclusion") or "unknown"))
        for name, r in latest_by_workflow.items()
        if r.get("conclusion") not in _ACCEPTABLE_CONCLUSIONS
    ]
    if failed:
        details = ", ".join(f"{n}: {c}" for n, c in failed)
        raise _ReleaserError(
            f"CIに失敗しています: {details}。"
            "gh run listでrun IDを、gh run view <id> --json jobsで失敗jobのIDを取得し、"
            "gh api repos/<owner>/<repo>/actions/jobs/<job ID>/logs --allow-escape-sequencesの全ログで原因を確認・修正してから"
            "releaserを再実行してください。"
        )
    logger.info("CIは全て成功しています。")


def _check_release_workflow(workflow_path: Path) -> None:
    text = workflow_path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    _validate_release_workflow_dict(data)


def _validate_release_workflow_dict(data: object) -> None:
    """`release.yaml`のパース済みデータを検証する。

    PyYAMLは`on:`キーをYAML 1.1仕様の真偽値`True`へ強制変換するため、
    `on`文字列キーと`True`キーの両方に対応する。
    """
    if not isinstance(data, dict):
        raise _ReleaserError(
            "release.yamlのトップレベルがマップではありません。"
            ".github/workflows/release.yamlをYAMLのマップへ修正してreleaserを再実行してください。"
        )
    on_section = data.get("on")
    if on_section is None:
        on_section = data.get(True)
    if not isinstance(on_section, dict):
        raise _ReleaserError(
            "release.yamlに`on`セクションが見つかりません。"
            ".github/workflows/release.yamlへon.workflow_dispatchを定義してreleaserを再実行してください。"
        )
    workflow_dispatch = on_section.get("workflow_dispatch")
    if not isinstance(workflow_dispatch, dict):
        raise _ReleaserError(
            "release.yamlに`workflow_dispatch`がありません。"
            ".github/workflows/release.yamlへon.workflow_dispatchを定義してreleaserを再実行してください。"
        )
    inputs = workflow_dispatch.get("inputs")
    if not isinstance(inputs, dict):
        raise _ReleaserError(
            "release.yamlの`workflow_dispatch.inputs`がありません。"
            ".github/workflows/release.yamlへon.workflow_dispatch.inputs.bumpを定義してreleaserを再実行してください。"
        )
    bump = inputs.get("bump")
    if not isinstance(bump, dict):
        raise _ReleaserError(
            "release.yamlに`bump`入力がありません。"
            ".github/workflows/release.yamlへon.workflow_dispatch.inputs.bumpを定義してreleaserを再実行してください。"
        )
    options = bump.get("options")
    if not isinstance(options, list):
        raise _ReleaserError(
            "release.yamlの`bump.options`が不正です。"
            ".github/workflows/release.yamlのbump.optionsをPATCH・MINOR・MAJORを含む配列へ修正してreleaserを再実行してください。"
        )
    required = {"PATCH", "MINOR", "MAJOR"}
    actual = {str(o) for o in options}
    missing = required - actual
    if missing:
        raise _ReleaserError(
            f"release.yamlの`bump.options`に必要な値がありません: {sorted(missing)}。"
            f".github/workflows/release.yamlのbump.optionsへ不足値を追加してreleaserを再実行してください。"
        )

    expected_sha = inputs.get("expected_sha")
    if not isinstance(expected_sha, dict) or expected_sha.get("required") is not True or expected_sha.get("type") != "string":
        raise _ReleaserError(
            "release.yamlに必須の文字列入力 `expected_sha` がありません。"
            "受信側のSHA照合をデフォルトブランチへ反映してから起動してください。"
        )


def _dispatch_release_workflow(target: _ReleaseTarget, bump: str) -> int:
    logger.info("release.yamlを起動する（%s %s %s、bump=%s）。", target.gh_repo, target.branch, target.sha, bump)
    # 応答を失った場合もサーバー側では起動済みかもしれないため、POSTは再送しない。  pyfltr: allow-comment
    guidance = f"gh run list --repo={target.gh_repo} --workflow=release.yamlで確認し、確認前に再dispatchしないでください。"
    try:
        result = _run_release_command(
            [
                "gh",
                "api",
                "--hostname",
                target.host,
                "--method",
                "POST",
                "-H",
                "X-GitHub-Api-Version: 2022-11-28",
                f"/repos/{target.repository}/actions/workflows/{_RELEASE_WORKFLOW_FILENAME}/dispatches",
                "--input",
                "-",
            ],
            input_text=json.dumps(
                {
                    "ref": target.branch,
                    "inputs": {"bump": bump, "expected_sha": target.sha},
                    "return_run_details": True,
                }
            ),
            timeout=_GH_READ_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired as e:
        raise _ReleaserError(f"release.yamlの起動応答を待って時間切れになりました。{guidance}") from e
    except ProcessReclaimError as e:
        raise _ReleaserError(f"release.yamlの起動に使った子プロセスを回収できません: {e.residual}。{guidance}") from e
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"終了コード {result.returncode}"
        raise _ReleaserError(f"release.yamlの起動に失敗しました: {detail}。{guidance}")
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        data = None
    run_id = data.get("workflow_run_id") if isinstance(data, dict) else None
    if type(run_id) is not int or run_id <= 0:
        raise _ReleaserError(f"起動応答に有効なrun IDがありません。{guidance}")
    return run_id


def _view_run(
    repo: str,
    run_id: int,
    *,
    attempts: int = _GH_READ_ATTEMPTS,
    timeout: float = _GH_READ_TIMEOUT_SEC,
) -> _RunState:
    data = _run_gh_json_read(
        ["gh", "run", "view", str(run_id), f"--repo={repo}", "--json=status,conclusion,headSha"],
        attempts=attempts,
        timeout=timeout,
        retry_not_found=True,
    )
    if not isinstance(data, dict):
        raise _ReleaserError(
            f"GitHub APIのrun状態応答がマップではありません。gh run view {run_id}で実行状態を確認してください。"
        )
    return cast("_RunState", data)


def _watch_run(
    repo: str,
    run_id: int,
    *,
    attempts: int = _GH_READ_ATTEMPTS,
    timeout: float = _GH_READ_TIMEOUT_SEC,
    sleep: collections.abc.Callable[[float], None] = time.sleep,
    random_uniform: collections.abc.Callable[[float, float], float] = random.uniform,
) -> None:
    """`gh run watch --compact --exit-status` でrunの完了を待機する。"""
    logger.info("release run %s の完了を待機する。", run_id)
    for attempt in range(attempts):
        result = subprocess.run(
            ["gh", "run", "watch", str(run_id), f"--repo={repo}", "--compact", "--exit-status"],
            check=False,
        )
        if result.returncode == 0:
            logger.info("release run %s が成功しました。", run_id)
            return

        state = _view_run(
            repo,
            run_id,
            attempts=attempts,
            timeout=timeout,
        )
        status = state.get("status")
        conclusion = state.get("conclusion")
        if status == "completed":
            if not isinstance(conclusion, str) or not conclusion:
                raise _ReleaserError(
                    f"release run {run_id} の完了結果を取得できませんでした。gh run view {run_id}で完了結果を確認してください。"
                )
            if conclusion in _ACCEPTABLE_CONCLUSIONS:
                logger.info("release run %s が成功しました。", run_id)
                return
            raise _ReleaserError(
                f"release run {run_id} が失敗しました（conclusion={conclusion}）。"
                f"gh run view {run_id} --json jobsで失敗jobのIDを取得し、"
                "gh api repos/<owner>/<repo>/actions/jobs/<job ID>/logs "
                "--allow-escape-sequencesの全ログで原因を確認・修正してください。"
            )
        if status not in _IN_PROGRESS_STATUSES:
            raise _ReleaserError(
                f"release run {run_id} の状態を判定できませんでした（status={status}）。"
                f"gh run view {run_id}で実行状態を確認してください。"
            )
        if attempt + 1 == attempts:
            raise _ReleaserError(
                f"release run {run_id} の状態取得が再試行上限に達しました。"
                f"gh run view {run_id}で実行状態を確認してください。"
                f"確認前に再dispatchしないでください。"
            )
        delay_limit = float(2**attempt)
        sleep(random_uniform(0.0, delay_limit))

    raise AssertionError("unreachable")


def _sync_local_repo() -> None:
    """現在branchのupstreamが属するリモートだけを取得し、上流branchへfast-forwardする。

    `fetch.all`が有効なリポジトリでは引数なしの`git fetch`・`git pull`が全リモートを取得するため、
    到達できない追加リモートがあるとリリース完了後の同期だけが失敗する。取得先はリモートを明示して1つに限定する。
    限定先は`@{upstream}`と同じ`branch.<branch>.remote`から求める。固定名で取得すると、upstreamが別のリモートを
    指す構成では取得されない古い追跡参照へのfast-forwardが成功扱いで終わり、ローカルが最新化されない。
    """
    logger.info("ローカルリポジトリを最新化する。")
    branch = _get_current_branch()
    result = subprocess.run(
        ["git", "config", "--get", f"branch.{branch}.remote"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    remote = result.stdout.strip()
    if result.returncode != 0 or not remote:
        raise _ReleaserError(
            f"ブランチ '{branch}' に上流ブランチが設定されていないため、ローカルリポジトリを同期できません。"
            f"リリースは完了しています。"
            f"git branch --set-upstream-to=<remote>/<branch>で上流を設定し、git "
            f"fetch <remote> --tagsとgit merge --ff-only @{{upstream}}で同期してください。"
        )
    _run_git_with_lock_recovery(["git", "fetch", remote, "--tags", "--prune"])
    _run_git_with_lock_recovery(["git", "merge", "--ff-only", "@{upstream}"])


def _run_git_with_lock_recovery(args: list[str]) -> None:
    """`git`の更新系コマンドを実行し、標準ロックの競合で失敗した場合は待機と回収の後に1回だけ再実行する。

    Gitはロック作成に失敗した時点で変更を始めていないため、再実行は安全である。
    標準エラーは取得して端末へ転送する。失敗は`subprocess.run(check=True)`と同じ`CalledProcessError`で報告する。
    """
    for attempt in range(2):
        result = subprocess.run(args, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", check=False)
        stderr = result.stderr if isinstance(result.stderr, str) else ""
        if stderr:
            sys.stderr.write(stderr)
        if result.returncode == 0:
            return
        if attempt == 0 and ".lock" in stderr:
            recovery = stale_lock.recover_after_failure(stderr, None, wait_seconds=stale_lock.lock_wait_seconds())
            if recovery.retry:
                continue
            if recovery.diagnosis is not None:
                guidance = "所有者が終了していることを確かめ、ロックを手動で削除してから再実行してください。"
                print(recovery.diagnosis.text(guidance), file=sys.stderr)
        raise subprocess.CalledProcessError(result.returncode, args, stderr=stderr)


if __name__ == "__main__":
    main()
