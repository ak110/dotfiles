"""push前後の実行ID差分でCI通過確認を待機する補助スクリプト。 pyfltr: allow-comment

push前に対象repository・destination ref・source refから解決したcommit SHAの実行IDをbaselineへ保存し、push後は
GitHub ActionsまたはGitLab CIの実行一覧からbaselineに存在しないIDだけを待機する。
一覧とジョブ取得の両方に明示的なrepositoryを指定し、一覧はdestination refとSHAで限定する。
境界条件（run未登録・コマンド失敗・登録遅延・cancelled後の後続run追跡・タイムアウト・シグナル）を明示的に扱う。
未報告の失敗を検出し未終了が残る場合は6を返す。同じbaselineまたは--failure-recordで再開すると、
既報の失敗では返らず残りを待つ。全体終了では全失敗を出力し、成功0・失敗1を返す。
GitLabは実行IDを指定すれば、その実行と子を待つ。
CI Lintでpushの非生成が確定し、対象の実行がない場合は8（CI実行対象外）を返す。
`agent-toolkit:publish-changes/references/ci.md`から参照される。
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import math
import os
import pathlib
import re
import signal
import sys
from collections.abc import Callable, Generator
from typing import NoReturn

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import wait_ci_failed_tests as _failed_tests
from agent_toolkit._atk.managed_temp import creation as _managed_temp_creation
from agent_toolkit._atk.managed_temp.errors import ManagedTempError as _ManagedTempError
from agent_toolkit._atk.wait_ci_forge import (
    _default_run_list_fn,
    _follow_target,
    _gh_job_list,
    _gh_run_list,
    _github_ci_configured,
    _glab_job_list,
    _glab_pipeline_list,
    _matches_local_push_target,
    _normalize_gitlab_pipeline,
    _resolve_forge,
    _resolve_sha,
    _run_forge_json_command,
    _waiting_run_list_fn,
)
from agent_toolkit._atk.wait_ci_polling import (
    _all_cancelled,
    _all_success,
    _discover,
    _run_ids,
    _wait_for_completion,
    wait_for_ci,
)
from agent_toolkit._atk.wait_ci_records import (
    _FIXED_CI_RECORD,
    _INFERRED_GITLAB_HOST,
    _NEXT_ACTION_INTERRUPTED,
    _NEXT_ACTION_SHA_RESOLUTION,
    _STDERR_FD,
    EXIT_CI_EXCLUDED,
    EXIT_CI_FAILED,
    EXIT_GH_ERROR,
    EXIT_INTERRUPTED,
    EXIT_NEW_FAILURE,
    EXIT_NO_CI_CONFIG,
    EXIT_NO_RUNS,
    EXIT_SUCCESS,
    EXIT_TIMEOUT,
    EXIT_USAGE,
    CiBaseline,
    FollowTarget,
    JobRecord,
    RunListError,
    RunRecord,
    _finish,
    _forge_error_next_action,
    _load_baseline,
    _validate_baseline_context,
    _write_baseline,
)
from agent_toolkit._common import next_action as _next_action

__all__ = [
    "CiBaseline",
    "EXIT_CI_EXCLUDED",
    "EXIT_CI_FAILED",
    "EXIT_GH_ERROR",
    "EXIT_INTERRUPTED",
    "EXIT_NEW_FAILURE",
    "EXIT_NO_CI_CONFIG",
    "EXIT_NO_RUNS",
    "EXIT_SUCCESS",
    "EXIT_TIMEOUT",
    "EXIT_USAGE",
    "FollowTarget",
    "JobRecord",
    "RunListError",
    "RunRecord",
    "_all_cancelled",
    "_all_success",
    "_default_run_list_fn",
    "_follow_target",
    "_gh_job_list",
    "_gh_run_list",
    "_github_ci_configured",
    "_glab_job_list",
    "_glab_pipeline_list",
    "_normalize_gitlab_pipeline",
    "_run_forge_json_command",
    "_wait_for_completion",
    "main",
    "wait_for_ci",
]


@contextlib.contextmanager
def _signal_handlers() -> Generator[None]:
    """待機の間だけSIGINT・SIGTERMで終了し、抜けるときに前の処理系へ戻す。  pyfltr: allow-comment

    `atk run-script`は同じプロセスで`main`を呼ぶため、戻さないと呼び出し元に処理系が残る。
    """

    def _handler(signum, _frame):
        os.write(
            _STDERR_FD,
            f"[wait_ci] シグナル{signum}受信で終了\n{_next_action.next_action_line(_NEXT_ACTION_INTERRUPTED)}\n".encode(),
        )
        sys.exit(EXIT_INTERRUPTED)

    previous = {number: signal.signal(number, _handler) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for number, handler in previous.items():
            # Python外で設定された処理系（`None`）は戻せないため、Pythonの既定へ戻す。  pyfltr: allow-comment
            signal.signal(number, signal.SIG_DFL if handler is None else handler)


def _positive_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError(f"0より大きい有限の値を指定してください: {value!r}")
    return parsed


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError(f"0以上の有限の値を指定してください: {value!r}")
    return parsed


def _full_sha(value: str) -> str:
    if re.fullmatch(r"[0-9a-fA-F]{40}", value) is None:
        raise argparse.ArgumentTypeError("40桁の完全長commit SHAを指定してください")
    return value.lower()


_NEXT_ACTION_BASELINE_MISMATCH = (
    "push前に同じ`--repo`・`--ref`・`--source-ref`で`--write-baseline`を取り直してから待機するか、"
    "baselineを使わない`--wait-sha`で対象commitの全runを待つ"
)


_NEXT_ACTION_USAGE = "`atk run-script wait-ci -- --help`で受理形式を確かめて引数を直し、起動し直す"


class _UsageErrorParser(argparse.ArgumentParser):
    """引数の誤りをtimeout（終了コード2）と区別できる終了コードで終える。

    argparseは引数の誤りを終了コード2で返し、本スクリプトの`EXIT_TIMEOUT`と重なる。
    手順書は終了コード2をtimeoutとして再呼び出しへ振り分けるため、引数の誤りは`EXIT_USAGE`で終える。
    """

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        _next_action.record_failure(f"CI待機の引数を受理できない: {message}", next_action=_NEXT_ACTION_USAGE)
        sys.exit(_finish(EXIT_USAGE, _NEXT_ACTION_USAGE))


def main(argv: list[str] | None = None) -> int:
    _outcome.force_utf8_stdio()
    with _signal_handlers():
        return _main(argv)


def _main(argv: list[str] | None) -> int:
    parser = _UsageErrorParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write-baseline", type=pathlib.Path, metavar="PATH", help="push前の実行IDを保存するJSONパス")
    mode.add_argument("--baseline", type=pathlib.Path, metavar="PATH", help="push前に保存したbaseline JSONパス")
    mode.add_argument(
        "--wait-sha",
        type=_full_sha,
        help="baselineを使わず待つ完全長commit SHA。--pipeline-idを併用する場合は指定の実行とその子だけを待つ",
    )
    parser.add_argument(
        "--pipeline-id",
        type=int,
        help="今回の明示起動に対応するGitLabの実行ID。初回の誤指定が確認できた場合は、新しい待機記録か固定前のbaselineを使う",
    )
    parser.add_argument(
        "--failure-record",
        type=pathlib.Path,
        metavar="PATH",
        help="--wait-shaの報告済み失敗を保存するJSON。同じ引数で終了コード6から待機を再開する",
    )
    parser.add_argument(
        "--repo",
        help=(
            "対象repository。--write-baselineと--wait-shaでは必須。--baselineでは省略するとbaselineの保存値を使い、"
            "指定するとbaselineの保存値と一致するかを確かめる。GitLabのホスト付き識別子とSSH指定はglabのホスト別API・認証設定を使う。"
            "明示HTTP(S) URLはscheme・authorityをAPI接続先と認証設定のホストキーに使う。"
            "ホスト省略のまま待機する場合はGITLAB_HOST・GITLAB_URI・GL_HOSTとglabの設定を使う"
        ),
    )
    parser.add_argument(
        "--ref",
        help=(
            "対象destination ref（例: refs/heads/main）。--write-baselineと--wait-shaでは必須。"
            "--baselineでは省略するとbaselineの保存値を使う"
        ),
    )
    parser.add_argument(
        "--source-ref",
        help=(
            "push元のローカルsource ref（例: HEAD）。--write-baselineと--wait-shaでは必須。"
            "--baselineでは省略するとbaselineの保存値を使う"
        ),
    )
    parser.add_argument(
        "--sha",
        help="対象commit SHA（省略時はbaseline作成でsource ref、待機でbaseline保存SHAを使用）",
    )
    parser.add_argument(
        "--timeout", type=_positive_float, default=270.0, help="全体タイムアウト秒数。省略時は270秒で打ち切る。"
    )
    parser.add_argument(
        "--poll-interval", type=_positive_float, default=20.0, help="ポーリング間隔秒数。省略時は20秒間隔とする。"
    )
    parser.add_argument(
        "--registration-grace", type=_non_negative_float, default=60.0, help="runが登録されるまで待つ秒数。省略時は60秒とする。"
    )
    parser.add_argument(
        "--subprocess-timeout",
        type=_positive_float,
        default=60.0,
        help="個別forge CLI実行のタイムアウト秒数。省略時は60秒で打ち切る。",
    )
    parser.add_argument(
        "--forge",
        choices=("auto", "github", "gitlab"),
        default="auto",
        help=(
            "対象ホスティング種別。省略時はautoとして--repoのホストから自動判定する。"
            "ホストを含まない場合は、同じプロジェクトパスのGit remoteとリポジトリ登録からホストが一意に決まる場合だけ判定する。"
            "--baselineで--repoを省略した場合はbaselineの保存値を使う。"
        ),
    )
    parser.add_argument(
        "--follow-cancelled",
        action="store_true",
        help="全runがcancelledの場合に、push先のref（--ref）の先端までの後続commitで実行されたrunの成功を追跡する",
    )
    args = parser.parse_args(argv)
    if args.pipeline_id is not None and (args.pipeline_id <= 0 or args.write_baseline is not None):
        parser.error("--pipeline-idには待機するGitLabの正の実行IDを指定してください")
    if args.wait_sha is not None and args.sha is not None:
        parser.error("--wait-shaと--shaは同時に指定できません")
    if args.failure_record is not None and args.wait_sha is None:
        parser.error("--failure-recordは--wait-shaと組み合わせて指定してください")
    baseline: CiBaseline | None = None
    if args.baseline is None:
        missing = [
            name
            for name, value in (("--repo", args.repo), ("--ref", args.ref), ("--source-ref", args.source_ref))
            if value is None
        ]
        if missing:
            parser.error(f"--write-baselineと--wait-shaでは次の引数が必須です: {', '.join(missing)}")
    record_path = args.baseline or args.failure_record
    if record_path is not None and (args.baseline is not None or record_path.exists()):
        try:
            baseline = _load_baseline(record_path)
        except RunListError as exc:
            error = "baseline検証に失敗" if args.baseline is not None else "待機記録の準備に失敗"
            print(f"[wait_ci] {error}: {exc}", file=sys.stderr)
            next_action = (
                _NEXT_ACTION_BASELINE_MISMATCH
                if args.baseline is not None
                else "対象に一致する書込可能な`--failure-record`を指定して再実行する"
            )
            return _finish(EXIT_GH_ERROR, next_action)
    inferred_from = None
    try:
        if baseline is None:
            original_repository = args.repo
            forge, args.repo = _resolve_forge(args.forge, original_repository)
            if args.repo != original_repository:
                inferred_from = original_repository
        else:
            inferred_from = baseline.inferred_from
            if args.repo is None or args.repo == inferred_from:
                args.repo = baseline.repository
            forge = baseline.forge if args.forge == "auto" else args.forge
            args.ref = baseline.ref if args.ref is None else args.ref
            args.source_ref = baseline.source_ref if args.source_ref is None else args.source_ref
    except RunListError as exc:
        print(f"[wait_ci] {exc}", file=sys.stderr)
        return _finish(
            EXIT_GH_ERROR, "ホストを含む `--repo` を指定し、必要なら `--forge github` または `--forge gitlab` を明示する"
        )
    pinned = baseline.pipeline_id if baseline is not None else None
    if pinned is not None and args.pipeline_id is not None and pinned != args.pipeline_id:
        parser.error(
            "待機記録の実行IDは変更できません。初回の誤指定と確認した場合に限り、"
            "新しい--failure-recordか、実行IDを固定する前に保存した--baselineで始め直してください"
        )
    if (
        args.pipeline_id is not None
        and forge != "gitlab"
        or (args.pipeline_id is not None or pinned is not None)
        and args.follow_cancelled
    ):
        parser.error("--pipeline-idはGitLabの元の待機対象と同じ値を指定し、--follow-cancelledと組み合わせない")
    token = _INFERRED_GITLAB_HOST.set(forge == "gitlab" and inferred_from is not None)
    try:
        return _run_wait(args, forge, baseline, inferred_from)
    finally:
        _INFERRED_GITLAB_HOST.reset(token)


def _run_wait(args: argparse.Namespace, forge: str, baseline: CiBaseline | None, inferred_from: str | None) -> int:
    explicit_sha = args.sha.lower() if args.sha is not None and re.fullmatch(r"[0-9a-fA-F]{40}", args.sha) else None
    if args.write_baseline is not None:
        if explicit_sha is None and not _matches_local_push_target(forge, args.repo, args.subprocess_timeout):
            print("[wait_ci] 現在の作業ツリーのpush先と --repo の接続先の一致を確認できません", file=sys.stderr)
            return _finish(
                EXIT_USAGE,
                "pushする作業ツリーでホスト付きの `--repo` を指定するか、そのツリーで解決した完全長SHAを `--sha` で指定する",
            )
        revision = args.sha if args.sha is not None else args.source_ref
        sha = explicit_sha or _resolve_sha(revision, args.subprocess_timeout)
        if sha is None:
            print(f"[wait_ci] {revision}のcommit解決に失敗（git rev-parse）", file=sys.stderr)
            return _finish(EXIT_GH_ERROR, _NEXT_ACTION_SHA_RESOLUTION)
        try:
            discover_runs = _waiting_run_list_fn(forge, args.repo, args.ref, args.subprocess_timeout, allow_unpublished=True)
            discovery = _discover(discover_runs(sha))
            if problems := discovery.issues + discovery.pending_registration:
                raise RunListError("run候補の取得が不完全: " + "; ".join(problems))
            baseline = CiBaseline(
                forge=forge,
                repository=args.repo,
                ref=args.ref,
                source_ref=args.source_ref,
                sha=sha,
                run_ids=frozenset(_run_ids(discovery.runs)),
                inferred_from=inferred_from,
            )
            _write_baseline(args.write_baseline, baseline)
        except (OSError, RunListError) as exc:
            print(f"[wait_ci] baseline作成に失敗: {exc}", file=sys.stderr)
            next_action = (
                "`--write-baseline`の保存先ディレクトリが存在し書き込めることを確かめて再実行する"
                if isinstance(exc, OSError)
                else _forge_error_next_action(args.repo, exc)
            )
            return _finish(EXIT_GH_ERROR, next_action)
        print(f"[wait_ci] baseline保存: {args.write_baseline} ({len(baseline.run_ids)}件)")
        return EXIT_SUCCESS
    if args.wait_sha is not None:
        record_path = args.failure_record
        try:
            if baseline is not None:
                _validate_baseline_context(baseline, forge, args.repo, args.ref, args.source_ref, args.wait_sha)
                if baseline.run_ids:
                    raise RunListError("--wait-shaの記録にbaselineの除外runが含まれている")
            else:
                baseline = CiBaseline(
                    forge,
                    args.repo,
                    args.ref,
                    args.source_ref,
                    args.wait_sha,
                    frozenset(),
                    inferred_from=inferred_from,
                    pipeline_id=args.pipeline_id,
                )
                if record_path is not None:
                    _write_baseline(record_path, baseline)
        except (OSError, RunListError) as exc:
            print(f"[wait_ci] 待機記録の準備に失敗: {exc}", file=sys.stderr)
            return _finish(EXIT_GH_ERROR, "対象に一致する書込可能な`--failure-record`を指定して再実行する")
        return _wait_from_record(args, baseline, record_path)
    assert baseline is not None
    try:
        if args.sha is None:
            sha = baseline.sha
        else:
            sha = explicit_sha or _resolve_sha(args.sha, args.subprocess_timeout)
            if sha is None:
                print(f"[wait_ci] {args.sha}のcommit解決に失敗（git rev-parse）", file=sys.stderr)
                return _finish(EXIT_GH_ERROR, _NEXT_ACTION_SHA_RESOLUTION)
        _validate_baseline_context(baseline, forge, args.repo, args.ref, args.source_ref, sha)
    except RunListError as exc:
        print(f"[wait_ci] baseline検証に失敗: {exc}", file=sys.stderr)
        return _finish(EXIT_GH_ERROR, _NEXT_ACTION_BASELINE_MISMATCH)
    return _wait_from_record(args, baseline, args.baseline)


def _failure_log_dir(path: pathlib.Path | None) -> Callable[[], pathlib.Path]:
    if path is not None:
        return lambda: path.with_name(f"{path.name}.logs")

    @functools.cache
    def create() -> pathlib.Path:
        try:
            return _managed_temp_creation.create_managed_temp("wait-ci-logs")
        except (_ManagedTempError, ValueError) as error:
            raise OSError(str(error)) from error

    return create


def _wait_from_record(args: argparse.Namespace, baseline: CiBaseline, path: pathlib.Path | None) -> int:
    """対象と報告済み集合を待機へ渡し、部分結果の返却前に同じ記録を更新する。"""

    def save(reported: set[str]) -> None:
        if path is not None:
            _write_baseline(path, dataclasses.replace(baseline, reported_failures=frozenset(reported)))

    if args.pipeline_id is not None and baseline.pipeline_id is None:
        if args.pipeline_id in baseline.run_ids:
            return _finish(EXIT_GH_ERROR, "baselineの取得後に起動した実行のIDを指定する")
        baseline = dataclasses.replace(baseline, pipeline_id=args.pipeline_id)
        if path is not None:
            try:
                _write_baseline(path, baseline)
            except OSError as exc:
                print(f"[wait_ci] 待機記録の準備に失敗: {exc}", file=sys.stderr)
                return _finish(EXIT_GH_ERROR, "対象に一致する書込可能な待機記録を指定して再実行する")
    with _FIXED_CI_RECORD.set(path is not None), _failed_tests.enabled(args.repo, _failure_log_dir(path)):
        return wait_for_ci(
            baseline.sha,
            args.timeout,
            args.poll_interval,
            args.registration_grace,
            args.follow_cancelled,
            args.subprocess_timeout,
            repository=args.repo,
            ref=args.ref,
            baseline_ids=baseline.run_ids,
            forge=baseline.forge,
            pipeline_id=baseline.pipeline_id,
            reported_failures=baseline.reported_failures,
            save_failures=save if path is not None else None,
        )


if __name__ == "__main__":
    sys.exit(main())
