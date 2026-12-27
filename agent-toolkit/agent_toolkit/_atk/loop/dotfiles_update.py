from __future__ import annotations

import dataclasses
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any, Literal

from agent_toolkit._atk import commit_ci
from agent_toolkit._atk.loop import children
from agent_toolkit._common import json_file, loop_cgroup, process_tree, state_paths
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt, redact_secrets
from agent_toolkit._git import remote as git_remote
from agent_toolkit._git.environment import repository_environment

_SUCCESS = commit_ci.State.SUCCESS
_RUN_SEARCH_LIMIT = 30
_COMMAND_TIMEOUT = 120
_UPDATE_TIMEOUT = 600
_VERSION_ATTEMPTS = 3
_VERSION_RETRY_SECONDS = 10
_EXCERPT_LINES = 30
_EXCERPT_CHARS = 2000
# `libexec/update_dotfiles.py`の`_REQUEST_ENV`と同じ名前。 pyfltr: allow-comment(連動先)
_REQUEST_ENV = "UPDATE_DOTFILES_REQUEST_ID"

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
    selection: CandidateStatus | None = None
    versions: Literal["match", "mismatch", "error"] | None = None
    seconds: float | None = None
    output: str = ""
    request: str | None = None


CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclasses.dataclass(frozen=True)
class _VersionResult:
    status: Literal["match", "mismatch", "error"]
    exit_code: int | None
    reason: str


VersionProbe = Callable[[pathlib.Path, str, str], _VersionResult]


def _default_run(
    argv: list[str], cwd: pathlib.Path, timeout: float, *, environment: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    extra = environment or {}
    if argv[1:2] == ["--published-head"] and loop_cgroup.in_service(os.getpid()):
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            result = process_tree.run_with_timeout(
                [*loop_cgroup.SCOPE, *argv],
                cwd=cwd,
                env={**os.environ, **extra},
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=errors,
            )
            output.seek(0)
            errors.seek(0)
            return subprocess.CompletedProcess(
                argv, result.returncode, output.read().decode(errors="replace"), errors.read().decode(errors="replace")
            )
    return process_tree.run_with_timeout(
        argv,
        cwd=cwd,
        env=repository_environment(**extra),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )


def _failure_output(completed: subprocess.CompletedProcess[str], fallback: str, *, last_line: bool = False) -> str:
    detail = diagnostic_excerpt((completed.stderr or completed.stdout).strip(), tail_lines=1 if last_line else None)
    return detail or fallback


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


def _first_attempt(repo: pathlib.Path, slug: str, run_id: object, run: CommandRunner) -> dict[str, Any]:
    unknown = {"status": "completed", "conclusion": None}
    completed = run(["gh", "api", f"repos/{slug}/actions/runs/{run_id}/attempts/1"], repo, _COMMAND_TIMEOUT)
    if completed.returncode != 0:
        return unknown
    try:
        payload = json.loads(completed.stdout)
    except ValueError:
        return unknown
    return payload if isinstance(payload, dict) else unknown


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
            "databaseId,headSha",
            "--limit",
            str(_RUN_SEARCH_LIMIT),
        ],
        repo,
        _COMMAND_TIMEOUT,
    )
    if completed.returncode != 0:
        return None, f"CI runを照会できない: {_failure_output(completed, f'終了コード{completed.returncode}')}"
    try:
        runs = json.loads(completed.stdout)
    except ValueError as error:
        return None, f"CI run一覧を解釈できない: {error}"
    if not isinstance(runs, list) or not runs:
        return None, "developのプッシュのCI runが見つからない"

    by_commit: dict[str, list[object]] = {}
    for item in runs:
        if isinstance(item, dict) and isinstance(sha := item.get("headSha"), str):
            by_commit.setdefault(sha, []).append(item.get("databaseId"))
    for sha, run_ids in by_commit.items():
        ancestor = run(["git", "merge-base", "--is-ancestor", sha, upstream], repo, _COMMAND_TIMEOUT)
        if ancestor.returncode != 0:
            continue
        # 反映は待たずに次の回でも見直すため、結論の出ていない実行は数えない。 pyfltr: allow-comment(判断の理由)
        attempts = [_first_attempt(repo, slug, run_id, run) for run_id in run_ids]
        if commit_ci.judge(item for item in attempts if commit_ci.run_state(item) in commit_ci.CONCLUSIVE) is _SUCCESS:
            return sha, ""
    return None, "初回のCIが完了・成功した公開候補が見つからない"


def _select_master_candidate(repo: pathlib.Path, upstream: str, run: CommandRunner) -> tuple[str | None, str]:
    completed = run(["git", "rev-parse", "--verify", f"{upstream}^{{commit}}"], repo, _COMMAND_TIMEOUT)
    if completed.returncode != 0:
        return None, f"追跡ref {upstream} の先端を取得できない"
    return completed.stdout.strip(), ""


def _comparison_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("バージョンの照合結果に重複した欄がある")
    return result


def _versions_up_to_date(repo: pathlib.Path, candidate: str, branch: str) -> _VersionResult:
    argv = ["serve", "versions", "--published", candidate, "--published-branch", branch, "--comparison-json"]
    try:
        checkout_root = repo.resolve(strict=True)
        completed = children.atk(argv, session_id=None, timeout=_COMMAND_TIMEOUT, cwd=checkout_root)
        for _ in range(_VERSION_ATTEMPTS - 1):
            if completed.returncode == 0:
                break
            time.sleep(_VERSION_RETRY_SECONDS)
            completed = children.atk(argv, session_id=None, timeout=_COMMAND_TIMEOUT, cwd=checkout_root)
    except subprocess.TimeoutExpired:
        return _VersionResult("error", None, "配布物のバージョンの照合が時間切れになった")
    except OSError, subprocess.SubprocessError:
        return _VersionResult("error", None, "配布物のバージョンを照合する子プロセスを実行できない")
    if completed.returncode != 0:
        detail = _failure_output(completed, "出力なし")
        return _VersionResult(
            "error", completed.returncode, f"配布物のバージョンを照合できない（終了{completed.returncode}、{detail}）"
        )
    try:
        payload = json.loads(completed.stdout, object_pairs_hook=_comparison_object)
    except ValueError, RecursionError:
        payload = None
    if (
        isinstance(payload, dict)
        and set(payload) == {"status", "published", "branch", "checkout"}
        and payload["published"] == candidate
        and payload["branch"] == branch
        and isinstance(checkout := payload["checkout"], str)
        and pathlib.Path(checkout).is_absolute()
        and pathlib.Path(checkout) == checkout_root
    ):
        if payload.get("status") == "match":
            return _VersionResult("match", completed.returncode, "一致")
        if payload.get("status") == "mismatch":
            return _VersionResult("mismatch", completed.returncode, "不一致")
    return _VersionResult("error", completed.returncode, "配布物のバージョンの照合結果を確認できない")


def _checkout_commit(repo: pathlib.Path, run: CommandRunner) -> str | None:
    completed = run(["git", "rev-parse", "--verify", "HEAD^{commit}"], repo, _COMMAND_TIMEOUT)
    head = completed.stdout.strip()
    if completed.returncode == 0 and len(head) in (40, 64) and all(char in "0123456789abcdef" for char in head):
        return head
    return None


def _candidate_is_ancestor(repo: pathlib.Path, candidate: str, head: str, run: CommandRunner) -> bool | None:
    if candidate == head:
        return True
    completed = run(
        ["git", "merge-base", "--is-ancestor", f"{candidate}^{{commit}}", f"{head}^{{commit}}"], repo, _COMMAND_TIMEOUT
    )
    if completed.returncode == 0:
        return True
    if completed.returncode == 1:
        shallow = run(["git", "rev-parse", "--is-shallow-repository"], repo, _COMMAND_TIMEOUT)
        if shallow.returncode == 0 and shallow.stdout.strip() == "false":
            return False
    return None


def _check_selected_candidate(
    repo: pathlib.Path, candidate: str, branch: str, run: CommandRunner, version_probe: VersionProbe
) -> CandidateResult:
    try:
        head = _checkout_commit(repo, run)
        if head is None:
            return CandidateResult("error", candidate, branch, "作業ツリーのHEADを確認できない")
        is_ancestor = _candidate_is_ancestor(repo, candidate, head, run)
        if is_ancestor is None:
            return CandidateResult("error", candidate, branch, "公開候補と作業ツリーのHEADの祖先関係を確認できない")
        # 配布物は候補から作るため、手元のHEADが先に進んでいても、どちらかに一致すれば更新済みである。
        # pyfltr: allow-comment(判断の理由)
        verification = version_probe(repo, head if is_ancestor else candidate, branch)
        if is_ancestor and candidate != head and verification.status == "mismatch":
            verification = version_probe(repo, candidate, branch)
        if _checkout_commit(repo, run) != head:
            return CandidateResult("error", candidate, branch, "バージョンの照合中にHEADが変わったか、確認できなくなった")
    except OSError, subprocess.SubprocessError:
        return CandidateResult("error", candidate, branch, "公開候補と作業ツリーのHEADを照合できない")
    if is_ancestor and verification.status == "match":
        return CandidateResult(
            "up_to_date", candidate, branch, "現行の配布物は公開候補か、それを含む作業ツリーのHEADに一致している"
        )
    return CandidateResult("update", candidate, branch, verification.reason if verification.status == "error" else "")


def select_candidate(
    repo: pathlib.Path,
    *,
    run: CommandRunner = _default_run,
    version_probe: VersionProbe = _versions_up_to_date,
) -> CandidateResult:
    up = run(["git", "rev-parse", "--abbrev-ref", "@{upstream}"], repo, _COMMAND_TIMEOUT)
    if up.returncode != 0:
        return CandidateResult("error", reason=f"追跡refを確認できない: {_failure_output(up, 'upstream未設定')}")
    upstream = up.stdout.strip()
    remote_name, _, branch = upstream.partition("/")
    if not remote_name or not branch:
        return CandidateResult("error", reason=f"追跡refの形式が不正: {upstream}")
    fetched = run(["git", "fetch", remote_name, branch], repo, _COMMAND_TIMEOUT)
    if fetched.returncode != 0:
        detail = _failure_output(fetched, f"終了コード{fetched.returncode}")
        return CandidateResult("error", branch=branch, reason=f"git fetchに失敗: {detail}")

    if branch == "develop":
        slug = _github_repo_slug(repo, run)
        if not slug:
            return CandidateResult("error", branch=branch, reason="originからGitHubリポジトリを特定できない")
        candidate, reason = _select_develop_candidate(repo, slug, upstream, run)
    elif branch == "master":
        candidate, reason = _select_master_candidate(repo, upstream, run)
    else:
        return CandidateResult("no_candidate", branch=branch, reason=f"自動更新の対象外のブランチ: {branch}")

    if candidate is None:
        return CandidateResult("no_candidate", branch=branch, reason=reason)
    return _check_selected_candidate(repo, candidate, branch, run, version_probe)


def update_command() -> str | None:
    name = "update-dotfiles.cmd" if os.name == "nt" else "update-dotfiles"
    return shutil.which(name) or shutil.which("update-dotfiles")


def _output_excerpt(completed: subprocess.CompletedProcess[str]) -> str:
    sections = []
    for label, output in (("標準エラー", completed.stderr), ("標準出力", completed.stdout)):
        excerpt = diagnostic_excerpt(output or "", tail_lines=_EXCERPT_LINES, tail_chars=_EXCERPT_CHARS, omission="…")
        if excerpt:
            sections.append(f"{label}の末尾:\n{excerpt}")
    return "\n".join(sections) or "出力なし"


def _full_output(completed: subprocess.CompletedProcess[str]) -> str:
    sections = [
        f"## {label}\n{output.strip()}"
        for label, output in (("標準エラー", completed.stderr or ""), ("標準出力", completed.stdout or ""))
        if output.strip()
    ]
    return redact_secrets("\n\n".join(sections)) or "出力なし"


def log_command(request: str) -> str:
    return f"update-dotfiles logs --request {request}"


def saved_log(repo: pathlib.Path, request: str | None, *, run: CommandRunner = _default_run, command: str | None = None) -> str:
    unidentified = "今回の更新の保存ログを特定できない"
    if request is None:
        return f"{unidentified}: 更新の依頼番号がない"
    executable = command or update_command()
    if not executable:
        return f"{unidentified}: update-dotfilesコマンドが見つからない"
    try:
        completed = run([executable, "logs", "--request", request], repo, _COMMAND_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        return f"{unidentified}: {type(error).__name__}"
    if completed.returncode != 0:
        return f"{unidentified}: {_failure_output(completed, f'終了コード{completed.returncode}')}"
    return redact_secrets(completed.stdout.strip()) or f"{unidentified}: 出力がない"


def _last_update() -> dict[str, Any]:
    """`update-dotfiles`は、誰が実行した回でも、開始と結果を`sync-report.json`（`pytools/_internal/sync_report.py`）に残す。
    配布物のバージョンの照合は、後続の工程の失敗（プラグインの導入など）を示さないため、この記録で補う。
    開始のままの記録は、途中で止められた回を示す。 pyfltr: allow-comment(判断の理由)
    """
    return json_file.read_object(state_paths.state_dir() / "sync-report.json") or {}


def _last_update_unfinished() -> bool:
    return _last_update().get("status") in {"running", "failed"}


def last_success_started() -> datetime.datetime | None:
    report = _last_update()
    if report.get("status") != "succeeded":
        return None
    try:
        return datetime.datetime.fromisoformat(str(report.get("started_at"))).astimezone()
    except ValueError:
        return None


def apply_update(
    repo: pathlib.Path,
    *,
    attempted: set[str],
    applied: str | None = None,
    run: CommandRunner = _default_run,
    command: str | None = None,
    version_probe: VersionProbe = _versions_up_to_date,
) -> UpdateResult:
    selected = select_candidate(repo, run=run, version_probe=version_probe)
    retry = _last_update_unfinished()
    if retry and selected.status == "up_to_date":
        selected = dataclasses.replace(selected, status="update", reason="")
    if selected.status == "up_to_date":
        return UpdateResult("up_to_date", candidate=selected.candidate, branch=selected.branch, reason=selected.reason)
    if selected.status != "update" or selected.candidate is None or selected.branch is None:
        return UpdateResult(
            "no_candidate", branch=selected.branch, reason=selected.reason or "公開候補なし", selection=selected.status
        )
    if selected.reason and selected.candidate == applied and not retry:
        return UpdateResult(
            "up_to_date",
            candidate=selected.candidate,
            branch=selected.branch,
            reason=f"反映を確かめ済みの候補のため更新しない（今回は{selected.reason}）",
        )
    if selected.candidate in attempted and not retry:
        return UpdateResult(
            "failed",
            candidate=selected.candidate,
            branch=selected.branch,
            reason=f"候補{selected.candidate[:12]}は既に更新を試行済みのため再実行しない"
            + (f"（{selected.reason}）" if selected.reason else ""),
        )
    executable = command or update_command()
    if not executable:
        return UpdateResult(
            "failed",
            candidate=selected.candidate,
            branch=selected.branch,
            reason="update-dotfilesコマンドが見つからない",
        )
    request = uuid.uuid4().hex
    started = time.monotonic()
    try:
        updated = run(
            [executable, "--published-head", selected.candidate], repo, _UPDATE_TIMEOUT, environment={_REQUEST_ENV: request}
        )
    except (subprocess.TimeoutExpired, process_tree.ReclaimError) as error:
        raise RuntimeError(f"{error}（この回の保存ログ: `{log_command(request)}`）") from error
    seconds = time.monotonic() - started
    verification = version_probe(repo, selected.candidate, selected.branch)
    versions = (f"更新前の{selected.reason}、更新後の" if selected.reason else "") + f"バージョンの照合: {verification.reason}"
    if updated.returncode != 0:
        return UpdateResult(
            "failed",
            candidate=selected.candidate,
            branch=selected.branch,
            reason=f"update-dotfilesが終了{updated.returncode}で失敗（{versions}）\n" + _output_excerpt(updated),
            exit_code=updated.returncode,
            versions_exit_code=verification.exit_code,
            versions=verification.status,
            seconds=seconds,
            output=_full_output(updated),
            request=request,
        )
    return UpdateResult(
        "updated",
        candidate=selected.candidate,
        branch=selected.branch,
        reason=f"候補{selected.candidate[:12]}へ更新した（update-dotfiles終了0、{versions}）",
        exit_code=0,
        versions_exit_code=verification.exit_code,
        versions=verification.status,
        seconds=seconds,
        output=_full_output(updated),
        request=request,
    )
