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
import time
from collections.abc import Callable, Generator
from typing import NoReturn

from agent_toolkit._atk import commit_ci
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import wait_ci_failed_tests as _failed_tests
from agent_toolkit._atk.ci_query_failures import QueryFailures
from agent_toolkit._atk.managed_temp import creation as _managed_temp_creation
from agent_toolkit._atk.managed_temp.errors import ManagedTempError as _ManagedTempError
from agent_toolkit._atk.wait_ci_forge import (
    follow_target,
    gh_job_list,
    gh_run_list,
    github_ci_configured,
    glab_job_list,
    glab_pipeline_list,
    matches_local_push_target,
    normalize_gitlab_pipeline,
    resolve_forge,
    resolve_sha,
    run_forge_json_command,
)
from agent_toolkit._atk.wait_ci_polling import (
    all_cancelled,
    wait_for_ci,
    wait_for_completion,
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
    finish,
    forge_error_next_action,
    load_baseline,
    validate_baseline_context,
    write_baseline,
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
    "all_cancelled",
    "follow_target",
    "gh_job_list",
    "gh_run_list",
    "github_ci_configured",
    "glab_job_list",
    "glab_pipeline_list",
    "normalize_gitlab_pipeline",
    "run_forge_json_command",
    "wait_for_completion",
    "main",
    "wait_for_ci",
]


@contextlib.contextmanager
def _signal_handlers() -> Generator[None]:
    """`atk run-script`は同じプロセスで`main`を呼ぶため、戻さないと呼び出し元に処理系が残る。
    pyfltr: allow-comment(判断の理由)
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
        raise argparse.ArgumentTypeError("40桁の完全長コミットSHAを指定してください")
    return value.lower()


_NEXT_ACTION_BASELINE_MISMATCH = (
    "プッシュ前に同じ`--repo`・`--ref`・`--source-ref`で`--write-baseline`を取り直してから待機するか、"
    "baselineを使わない`--wait-sha`で対象コミットの全runを待つ"
)


_NEXT_ACTION_USAGE = "`atk run-script wait-ci -- --help`で受理形式を確かめて引数を直し、起動し直す"


class _UsageErrorParser(argparse.ArgumentParser):
    """argparseは引数の誤りを終了コード2で返し、本スクリプトの`EXIT_TIMEOUT`と重なる。
    手順書は終了コード2をタイムアウトとして再呼び出しへ振り分けるため、引数の誤りは`EXIT_USAGE`で終える。
    pyfltr: allow-comment(外部制約)
    """

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        _next_action.record_failure(f"CI待機の引数を受理できない: {message}", next_action=_NEXT_ACTION_USAGE)
        sys.exit(finish(EXIT_USAGE, _NEXT_ACTION_USAGE))


def main(argv: list[str] | None = None) -> int:
    _outcome.force_utf8_stdio()
    with _signal_handlers():
        return _main(argv)


def _main(argv: list[str] | None) -> int:
    parser = _UsageErrorParser(
        prog="atk run-script wait-ci",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="指定したコミットのCI（GitHub ActionsかGitLab CI）が終わるまで待つ。\n"
        "終了0は成功、1は失敗、6は失敗を見つけたがまだ動いている検査がある（同じ引数で再実行すると残りを待つ）、8はCIの対象外。",
        epilog="実行例:\n"
        "  atk run-script wait-ci -- --wait-sha <完全OID> --failure-record <新しいJSONの絶対パス> "
        "--repo <所有者/名前> --forge github --ref refs/heads/<branch>\n"
        "プッシュ前の実行と区別する時は、プッシュ前に--write-baseline、プッシュ後に--baselineへ同じファイルを渡す。",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write-baseline", type=pathlib.Path, metavar="PATH", help="プッシュ前の実行IDを保存する新しいJSON")
    mode.add_argument(
        "--baseline", type=pathlib.Path, metavar="PATH", help="--write-baselineで保存したJSON。これにない実行だけを待つ"
    )
    mode.add_argument(
        "--wait-sha",
        type=_full_sha,
        help="baselineを使わずに待つコミットの完全OID",
    )
    parser.add_argument(
        "--pipeline-id",
        type=int,
        help="自分で起動したGitLabの実行ID。その実行と子だけを待つ",
    )
    parser.add_argument(
        "--failure-record",
        type=pathlib.Path,
        metavar="PATH",
        help="--wait-sha用。報告済みの失敗を残すJSON",
    )
    parser.add_argument(
        "--repo",
        help=("対象リポジトリ（--baselineでは省略できる）。GitLabはホスト付きで渡す"),
    )
    parser.add_argument(
        "--ref",
        help=("プッシュ先のref（例: refs/heads/main。--baselineでは省略できる）"),
    )
    parser.add_argument(
        "--source-ref",
        help=("プッシュ元のローカルのref（例: HEAD。--write-baselineだけで必須）"),
    )
    parser.add_argument(
        "--sha",
        help="対象のコミット。省略すると--source-refかbaselineの値",
    )
    parser.add_argument("--timeout", type=_positive_float, default=270.0, help="待つ上限の秒数（省略時は270）")
    parser.add_argument("--poll-interval", type=_positive_float, default=20.0, help="確かめる間隔の秒数（省略時は20）")
    parser.add_argument(
        "--registration-grace", type=_non_negative_float, default=60.0, help="実行が登録されるまで待つ秒数（省略時は60）"
    )
    parser.add_argument(
        "--subprocess-timeout",
        type=_positive_float,
        default=60.0,
        help="ghやglabの1回の上限の秒数（省略時は60）",
    )
    parser.add_argument(
        "--forge",
        choices=("auto", "github", "gitlab"),
        default="auto",
        help=("ホスティングの種類。省略時は--repoのホスト名と、gh・glabに登録したホストから決める"),
    )
    parser.add_argument(
        "--follow-cancelled",
        action="store_true",
        help="全ての実行が取り消された時に、後のコミットの成功を代わりに確かめる",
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
            if value is None and (name != "--source-ref" or args.write_baseline is not None)
        ]
        if missing:
            mode_name = "--wait-sha" if args.write_baseline is None else "--write-baseline"
            parser.error(f"{mode_name}では次の引数が必須です: {', '.join(missing)}")
    record_path = args.baseline or args.failure_record
    if record_path is not None and (args.baseline is not None or record_path.exists()):
        try:
            baseline = load_baseline(record_path)
        except RunListError as exc:
            error = "baseline検証に失敗" if args.baseline is not None else "待機記録の準備に失敗"
            print(f"[wait_ci] {error}: {exc}", file=sys.stderr)
            next_action = (
                _NEXT_ACTION_BASELINE_MISMATCH
                if args.baseline is not None
                else "対象に一致する書込可能な`--failure-record`を指定して再実行する"
            )
            return finish(EXIT_GH_ERROR, next_action)
    inferred_from = None
    try:
        if baseline is None:
            original_repository = args.repo
            forge, args.repo = resolve_forge(args.forge, original_repository)
            if args.repo != original_repository:
                inferred_from = original_repository
        else:
            inferred_from = baseline.inferred_from
            if args.repo is None or args.repo == inferred_from:
                args.repo = baseline.repository
            forge = baseline.forge if args.forge == "auto" else args.forge
            args.ref = baseline.ref if args.ref is None else args.ref
            if args.source_ref is None and args.baseline is not None:
                args.source_ref = baseline.source_ref
    except RunListError as exc:
        print(f"[wait_ci] {exc}", file=sys.stderr)
        return finish(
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
        if explicit_sha is None and not matches_local_push_target(forge, args.repo, args.subprocess_timeout):
            print("[wait_ci] 現在の作業ツリーのプッシュ先と --repo の接続先の一致を確認できません", file=sys.stderr)
            return finish(
                EXIT_USAGE,
                "プッシュする作業ツリーでホスト付きの `--repo` を指定するか、"
                "そのツリーで解決した完全長SHAを `--sha` で指定する",
            )
        revision = args.sha if args.sha is not None else args.source_ref
        sha = explicit_sha or resolve_sha(revision, args.subprocess_timeout)
        if sha is None:
            print(f"[wait_ci] {revision}のコミット解決に失敗（git rev-parse）", file=sys.stderr)
            return finish(EXIT_GH_ERROR, _NEXT_ACTION_SHA_RESOLUTION)
        try:
            baseline = CiBaseline(
                forge=forge,
                repository=args.repo,
                ref=args.ref,
                source_ref=args.source_ref,
                sha=sha,
                run_ids=_baseline_ids(args, forge, sha),
                inferred_from=inferred_from,
            )
            write_baseline(args.write_baseline, baseline)
        except (OSError, RunListError) as exc:
            print(f"[wait_ci] baseline作成に失敗: {exc}", file=sys.stderr)
            next_action = (
                "`--write-baseline`の保存先ディレクトリが存在し書き込めることを確かめて再実行する"
                if isinstance(exc, OSError)
                else forge_error_next_action(args.repo, exc)
            )
            return finish(EXIT_GH_ERROR, next_action)
        print(f"[wait_ci] baseline保存: {args.write_baseline} ({len(baseline.run_ids)}件)")
        return EXIT_SUCCESS
    if args.wait_sha is not None:
        record_path = args.failure_record
        try:
            if baseline is not None:
                validate_baseline_context(baseline, forge, args.repo, args.ref, args.source_ref, args.wait_sha)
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
                    write_baseline(record_path, baseline)
        except (OSError, RunListError) as exc:
            print(f"[wait_ci] 待機記録の準備に失敗: {exc}", file=sys.stderr)
            return finish(EXIT_GH_ERROR, "対象に一致する書込可能な`--failure-record`を指定して再実行する")
        return _wait_from_record(args, baseline, record_path)
    assert baseline is not None
    try:
        if args.sha is None:
            sha = baseline.sha
        else:
            sha = explicit_sha or resolve_sha(args.sha, args.subprocess_timeout)
            if sha is None:
                print(f"[wait_ci] {args.sha}のコミット解決に失敗（git rev-parse）", file=sys.stderr)
                return finish(EXIT_GH_ERROR, _NEXT_ACTION_SHA_RESOLUTION)
        validate_baseline_context(baseline, forge, args.repo, args.ref, args.source_ref, sha)
    except RunListError as exc:
        print(f"[wait_ci] baseline検証に失敗: {exc}", file=sys.stderr)
        return finish(EXIT_GH_ERROR, _NEXT_ACTION_BASELINE_MISMATCH)
    return _wait_from_record(args, baseline, args.baseline)


def _baseline_ids(args: argparse.Namespace, forge: str, sha: str) -> frozenset[int]:
    deadline = time.monotonic() + args.timeout
    remaining = args.timeout
    failures = QueryFailures()
    while True:
        timeout = min(args.subprocess_timeout, remaining)
        discover = commit_ci.run_list_fn(forge, args.repo, args.ref, timeout, allow_unpublished=True)
        try:
            discovery = commit_ci.as_discovery(discover(sha))
            if problems := discovery.issues + discovery.pending_registration:
                raise RunListError("run候補の取得が不完全: " + "; ".join(problems))
        except RunListError as exc:
            failures.add(str(exc))
            remaining = deadline - time.monotonic()
            if forge != "github" or not failures.limited or remaining <= 0:
                raise
            time.sleep(failures.pause(args.poll_interval, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            continue
        if time.monotonic() >= deadline:
            raise RunListError("プッシュ前のCIの照会期限を超過")
        return frozenset(commit_ci.run_ids(discovery.runs))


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
    def save(reported: set[str]) -> None:
        if path is not None:
            write_baseline(path, dataclasses.replace(baseline, reported_failures=frozenset(reported)))

    if args.pipeline_id is not None and baseline.pipeline_id is None:
        if args.pipeline_id in baseline.run_ids:
            return finish(EXIT_GH_ERROR, "baselineの取得後に起動した実行のIDを指定する")
        baseline = dataclasses.replace(baseline, pipeline_id=args.pipeline_id)
        if path is not None:
            try:
                write_baseline(path, baseline)
            except OSError as exc:
                print(f"[wait_ci] 待機記録の準備に失敗: {exc}", file=sys.stderr)
                return finish(EXIT_GH_ERROR, "対象に一致する書込可能な待機記録を指定して再実行する")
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
