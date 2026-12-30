from __future__ import annotations

import contextvars
import dataclasses
import json
import pathlib
import re
import sys
from collections.abc import Callable
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._atk import wait_ci_failed_tests as _failed_tests
from agent_toolkit._atk.ci_conclusions import State, conclusion_state
from agent_toolkit._atk.ci_query_failures import RATE_LIMIT_NEXT_ACTION, is_rate_limited
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import forge_cli as _forge_cli
from agent_toolkit._git import remote as _git_remote
lazy from agent_toolkit._atk import wait_ci_gitlab_diagnostics as _gitlab_diagnostics

# `EXIT_GH_ERROR`はGitHub専用実装だった当時の名称を公開契約として維持する。 pyfltr: allow-comment(判断の理由)
EXIT_SUCCESS = 0


EXIT_CI_FAILED = 1


EXIT_TIMEOUT = 2


EXIT_GH_ERROR = 3


EXIT_NO_RUNS = 4


EXIT_NO_CI_CONFIG = 5


EXIT_NEW_FAILURE = 6


EXIT_USAGE = 7


EXIT_CI_EXCLUDED = 8


EXIT_INTERRUPTED = 130


_STDERR_FD = 2


_GH_JSON_FIELDS = "name,workflowName,event,status,conclusion,url,databaseId,headSha,createdAt"


_BASELINE_VERSION = 2


RunRecord = dict[str, Any]


class JobRecord(TypedDict):
    name: str
    status: str
    conclusion: str | None
    url: object
    databaseId: int
    allowFailure: bool
    checkRunUrl: NotRequired[object]
    runId: NotRequired[int]


type Failure = tuple[RunRecord | JobRecord, _failed_tests.FailureKind]


@dataclasses.dataclass(frozen=True)
class RunDiscovery:
    runs: list[RunRecord]
    issues: tuple[str, ...] = ()
    pending_registration: tuple[str, ...] = ()


WaitRunListFn = Callable[[str], list[RunRecord] | RunDiscovery]


JobListFn = Callable[[RunRecord], list[JobRecord]]


@dataclasses.dataclass(frozen=True)
class FollowTarget:
    relation: Literal["descendant", "same", "diverged"]
    follow_shas: tuple[str, ...] = ()


FollowTargetFn = Callable[[str], FollowTarget]


_NEXT_ACTION_TIMEOUT = "同じ引数で再実行すると待機を続けられる。CIの所要時間が長い場合は`--timeout`を延ばして再実行する"


_NEXT_ACTION_FORGE_ERROR = (
    "`gh auth status`（GitLabは`glab auth status`）で認証とネットワーク到達を確かめ、同じ引数で再実行する"
)


_NEXT_ACTION_NO_RUNS = (
    "プッシュ先のrefとCI定義のトリガー条件（対象のブランチ・パス）を確かめる。"
    "登録が遅いだけの場合は`--registration-grace`を延ばして再実行する"
)


_NEXT_ACTION_REGISTRATION_PENDING = (
    "対象の完全SHAで登録の反映を確かめ、必要なら `--registration-grace` を延ばして同じ引数で再実行する"
)


_NEXT_ACTION_SUCCESS = (
    "公開を担当しているなら、続くリリースの判定と公開後の操作を"
    "`agent-toolkit:publish-changes/SKILL.md`「プロジェクト固有の公開後の操作とリリース」で決める"
)


_NEXT_ACTION_NO_CI_CONFIG = "CI定義なしとして、ローカル検証の成功と組にして次の工程へ進む"


_NEXT_ACTION_CI_EXCLUDED = "ローカル検証の成功を確認し、CI実行対象外の証拠と合わせて公開判定へ進む"


_NEXT_ACTION_FOLLOW_DIVERGED = (
    "プッシュ先のブランチが対象SHAを含まなくなった（強制プッシュでの置き換えかブランチの削除）。"
    "置き換えた主体と理由を確かめ、対象SHAのCI結果が必要なら改めてプッシュして待機する"
)

_NEXT_ACTION_INTERRUPTED = "同じ引数で再実行すると待機を再開できる"


_NEXT_ACTION_SHA_RESOLUTION = (
    "リビジョンの綴りを確かめる。リモートにだけあるコミットなら`git fetch`してから、"
    "作業ディレクトリが対象リポジトリであることを確かめて再実行する"
)


def finish(code: int, next_action: str) -> int:
    print(_next_action.next_action_line(next_action), file=sys.stderr, flush=True)
    return code


_INFERRED_GITLAB_HOST = contextvars.ContextVar("wait_ci_inferred_gitlab_host", default=False)
EARLY_FAILURE_GUIDANCE = contextvars.ContextVar("wait_ci_early_failure_guidance", default="")
_FIXED_CI_RECORD = contextvars.ContextVar("wait_ci_fixed_record", default=False)


def forge_error_next_action(repository: str, error: RunListError | None = None, *, fallback: str | None = None) -> str:
    if isinstance(error, GitLabNotFound):
        return _gitlab_diagnostics.not_found_next_action(repository, fixed_record=_FIXED_CI_RECORD.get())
    if error is not None and is_rate_limited(str(error)):
        return RATE_LIMIT_NEXT_ACTION
    if fallback is not None:
        return fallback
    if _INFERRED_GITLAB_HOST.get():
        host = _git_remote.parse_remote_location(repository).hostname
        return f"`{host}` のglabホスト別設定で認証とネットワーク到達を確かめ、同じ引数で再実行する"
    return _NEXT_ACTION_FORGE_ERROR


def failure_next_action(
    record: RunRecord | JobRecord, record_type: _failed_tests.FailureKind, repository: str, forge: str
) -> str:
    identifier = str(record.get("databaseId", "?"))
    return _forge_cli.failure_next_action(
        forge, repository, identifier, job=record_type == "job", inferred_host=_INFERRED_GITLAB_HOST.get()
    )


def emit_cancelled_jobs(runs: list[RunRecord], jobs: list[JobRecord], forge: str, repository: str) -> None:
    failed_runs = {run["databaseId"] for run in runs if run.get("conclusion") != "success"}
    for job in jobs:
        if job.get("runId") not in failed_runs or job.get("conclusion") != "cancelled":
            continue
        details = f"打ち切りジョブ: {job.get('name', '?')} (cancelled)"
        if url := job.get("url"):
            details += f" 詳細: {url}"
        if forge == "github" and isinstance(check := job.get("checkRunUrl"), str) and check:
            details += f" チェック注釈: {check.rstrip('/')}/annotations"
        print(details, file=sys.stderr, flush=True)
        print(f"  ステップログ: {failure_next_action(job, 'job', repository, forge)}", file=sys.stderr, flush=True)


class RunListError(RuntimeError):
    pass


class GitLabNotFound(RunListError):
    pass


@dataclasses.dataclass(frozen=True)
class CiBaseline:
    forge: str
    repository: str
    ref: str
    source_ref: str | None
    sha: str
    run_ids: frozenset[int]
    reported_failures: frozenset[str] = frozenset()
    inferred_from: str | None = None
    pipeline_id: int | None = None


RepositoryTarget = _git_remote.RemoteLocation


def write_baseline(path: pathlib.Path, baseline: CiBaseline) -> None:
    payload = {
        "version": _BASELINE_VERSION,
        "forge": baseline.forge,
        "repository": baseline.repository,
        "ref": baseline.ref,
        "source_ref": baseline.source_ref,
        "sha": baseline.sha,
        "run_ids": sorted(baseline.run_ids),
        "reported_failures": sorted(baseline.reported_failures),
    }
    if baseline.inferred_from is not None:
        payload["inferred_from"] = baseline.inferred_from
    if baseline.pipeline_id is not None:
        payload["pipeline_id"] = baseline.pipeline_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)}\n", encoding="utf-8")


def load_baseline(path: pathlib.Path) -> CiBaseline:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RunListError(f"baselineの読み込みに失敗: {path}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("version") != _BASELINE_VERSION:
        raise RunListError(f"baselineのversionまたはJSON構造が不正: {path}")
    string_fields = ("forge", "repository", "ref", "sha", *(["source_ref"] if payload.get("source_ref") is not None else []))
    if "source_ref" not in payload or not all(
        isinstance(payload.get(field), str) and payload[field] for field in string_fields
    ):
        raise RunListError(f"baselineの対象識別子が不正: {path}")
    run_ids = payload.get("run_ids")
    if not isinstance(run_ids, list):
        raise RunListError(f"baselineのrun_idsが不正: {path}")
    validated_run_ids: list[int] = []
    for run_id in run_ids:
        if not isinstance(run_id, int) or isinstance(run_id, bool):
            raise RunListError(f"baselineのrun_idsが不正: {path}")
        validated_run_ids.append(run_id)
    reported = payload.get("reported_failures", [])
    if not isinstance(reported, list) or not all(
        isinstance(item, str) and re.fullmatch(r"(?:run|job):[0-9]+", item) for item in reported
    ):
        raise RunListError(f"baselineのreported_failuresが不正: {path}")
    inferred_from = payload.get("inferred_from")
    if inferred_from is not None and (not isinstance(inferred_from, str) or not inferred_from):
        raise RunListError(f"baselineのinferred_fromが不正: {path}")
    pipeline_id = payload.get("pipeline_id")
    if pipeline_id is not None and (type(pipeline_id) is not int or pipeline_id <= 0 or payload["forge"] != "gitlab"):
        raise RunListError(f"待機記録のpipeline_idが不正: {path}")
    return CiBaseline(
        forge=payload["forge"],
        repository=payload["repository"],
        ref=payload["ref"],
        source_ref=payload["source_ref"],
        sha=payload["sha"],
        run_ids=frozenset(validated_run_ids),
        reported_failures=frozenset(reported),
        inferred_from=inferred_from,
        pipeline_id=pipeline_id,
    )


def validate_baseline_context(
    baseline: CiBaseline,
    forge: str,
    repository: str,
    ref: str,
    source_ref: str | None,
    sha: str,
) -> None:
    actual = (baseline.forge, baseline.repository, baseline.ref, baseline.source_ref, baseline.sha)
    expected = (forge, repository, ref, source_ref, sha)
    if actual != expected:
        raise RunListError(Check.MISTAKE.explain(f"baselineの対象が不一致: baseline={actual!r}, requested={expected!r}"))


def print_progress(elapsed: float, msg: str) -> None:
    print(f"[wait_ci] {elapsed:.0f}s: {msg}", file=sys.stderr, flush=True)


def emit_summary(runs: list[RunRecord]) -> None:
    for r in runs:
        print(f"{r.get('name', '?')}: {r.get('status', '?')}/{r.get('conclusion', '?')} {r.get('url', '')}")


def _emit_failure_summary(record: RunRecord | JobRecord, record_type: _failed_tests.FailureKind) -> None:
    state = record.get("conclusion") or record.get("status") or "?"
    print(f"{record_type} {record.get('name', '?')}: {state} {record.get('url', '')}")


def emit_failures(failures: list[Failure], forge: str) -> frozenset[int]:
    details = _failed_tests.describe_failures(failures, forge)
    for record, kind in failures:
        _emit_failure_summary(record, kind)
        for line in details.lines.get(record.get("databaseId"), []) if kind == "job" else []:
            print(line, flush=True)
    return details.saved


# エージェント環境のatkは標準出力を終了後にまとめて出す。
# 次の操作（標準エラー）が失敗の一覧より先に届くため、一覧の位置を参照しない。 pyfltr: allow-comment(判断の理由)
_NEXT_ACTION_SAVED_LOGS = (
    "失敗ジョブの一覧で各ジョブの`ログ:`に示した保存済みの全ジョブログの失敗箇所を読んで原因を調べる"
    "（取得済みのため取り直さない）"
)


def logs_next_action(
    failures: list[Failure],
    saved: frozenset[int],
    repository: str,
    forge: str,
    *,
    known_jobs: list[Failure],
) -> list[str]:
    runs_with_jobs = {record.get("runId") for record, kind in known_jobs if kind == "job"}
    fetch = [
        failure_next_action(record, kind, repository, forge)
        for record, kind in failures
        if (kind == "job" and record.get("databaseId") not in saved)
        or (kind == "run" and record.get("databaseId") not in runs_with_jobs)
    ]
    if not saved:
        return fetch
    if not fetch:
        return [_NEXT_ACTION_SAVED_LOGS]
    return [_NEXT_ACTION_SAVED_LOGS, "それ以外の失敗は次で取得する: " + "。".join(fetch)]


def _stopped(conclusion: object) -> bool:
    return conclusion_state(conclusion) in {State.FAILURE, State.HELD}


def find_failures(runs: list[RunRecord], jobs: list[JobRecord]) -> list[Failure]:
    failed_runs = [run for run in runs if run.get("status") == "completed" and _stopped(run.get("conclusion"))]
    failed_jobs = [job for job in jobs if _stopped(job.get("conclusion")) and not job.get("allowFailure")]
    return [*((run, "run") for run in failed_runs), *((job, "job") for job in failed_jobs)]


_GITLAB_PENDING_STATUSES = frozenset(
    {
        "created",
        "waiting_for_resource",
        "preparing",
        "waiting_for_callback",
        "pending",
        "running",
        "canceling",
        "scheduled",
    }
)
_PENDING_JOB_STATUSES = _GITLAB_PENDING_STATUSES | {"queued", "in_progress", "waiting"}


def snapshot_completed(runs: list[RunRecord], jobs: list[JobRecord]) -> bool:
    # 手動ジョブで止まったGitLabのパイプラインでは、後ろの段階の`created`が自動では進まない。 pyfltr: allow-comment(外部制約)
    held = {run.get("databaseId") for run in runs if conclusion_state(run.get("conclusion")) is State.HELD}
    return _all_completed(runs) and not any(
        job.get("status") in _PENDING_JOB_STATUSES and not (job.get("status") == "created" and job.get("runId") in held)
        for job in jobs
    )


def report_new_failures(
    runs: list[RunRecord],
    jobs: list[JobRecord],
    forge: str,
    repository: str,
    reported: set[str],
    save: Callable[[set[str]], None] | None,
) -> int | None:
    if snapshot_completed(runs, jobs):
        return None
    new: list[Failure] = []
    for record, kind in find_failures(runs, jobs):
        identifier = record.get("databaseId")
        if not isinstance(identifier, int) or isinstance(identifier, bool) or identifier < 0:
            print(f"[wait_ci] 失敗{kind}のdatabaseIdが不正: {identifier!r}", file=sys.stderr)
            return finish(EXIT_GH_ERROR, "forgeの失敗一覧の識別子を確認し、同じ引数で再実行する")
        key = f"{kind}:{identifier}"
        if key not in reported:
            new.append((record, kind))
            reported.add(key)
    if not new:
        return None
    if save is not None:
        try:
            save(reported)
        except OSError as exc:
            print(f"[wait_ci] 報告済み失敗の保存に失敗: {exc}", file=sys.stderr)
            return finish(EXIT_GH_ERROR, "待機記録の保存先が書き込めることを確かめ、同じ引数で再実行する")
    saved_logs = emit_failures(new, forge)
    resume = EARLY_FAILURE_GUIDANCE.get() or (
        "同じ引数で呼び直すと残りのジョブの終了まで待てる"
        if save is not None
        else "`--failure-record <記録ファイル>`を付けて呼び直し、以降は同じ引数で残りのジョブの終了まで待つ"
    )
    actions = logs_next_action(new, saved_logs, repository, forge, known_jobs=find_failures(runs, jobs))
    return finish(EXIT_NEW_FAILURE, "。".join([*actions, resume]))


def _all_completed(runs: list[RunRecord]) -> bool:
    return len(runs) > 0 and all(r.get("status") == "completed" for r in runs)
