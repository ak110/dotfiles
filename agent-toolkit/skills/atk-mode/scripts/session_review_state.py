"""非同期振り返りの待ち状態を照会し、準備済み範囲を成功確定する。"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Any

import filelock
from agent_toolkit._atk import (
    config,
    review_quality_sources,
    run_skill_batch,
    run_skill_batch_lines,
    session_review_uwi_threads,
)
from agent_toolkit._atk.wi import add_reports
from agent_toolkit._common import next_action, session_review, session_review_analysis, session_review_lines
from agent_toolkit._common.next_action import for_error


class _AnalysisIncomplete(next_action.ActionableError):
    pass


def _review_owner(host: str, session_id: str) -> dict[str, str | None]:
    key = session_review.key(host, session_id)
    target = {"host": host, "session_id": session_id}
    root = session_review.directory()
    state: dict[str, str | None] = {"status": "available", "batch_run_id": None, "processed_scope": None}
    if not root.is_dir():
        return state
    try:
        with filelock.FileLock(root / "batch.lock", timeout=0):
            processed = session_review.previous_scope(target)
            state["processed_scope"] = str(processed) if processed is not None else None
            try:
                failure_key = session_review.read(root / "pending" / f"{key}.json").get("failure_key")
            except FileNotFoundError:
                failure_key = None
            for path in sorted((root / "runs").glob("*.json")):
                try:
                    batch = session_review.BatchWriter(path).load()
                except FileNotFoundError:
                    continue
                if not any(item.key == key for item in batch.targets):
                    continue
                live = batch.status == session_review.BatchStatus.RUNNING and run_skill_batch.execution_live(
                    {**batch.model_dump(mode="json", exclude_unset=True), "manifest_path": str(path)}
                )
                deferred = (
                    batch.status == session_review.BatchStatus.USAGE_LIMIT_PAUSED
                    or batch.status == session_review.BatchStatus.FAILED
                    and batch.failure_key == failure_key
                    or batch.status == session_review.BatchStatus.RUNNING
                    and batch.analysis_succeeded
                )
                if live or (deferred and config.resolve_mutable_setting("session_review_auto_start") != "false"):
                    return {**state, "status": "batch", "batch_run_id": batch.run_id}
    except filelock.Timeout:
        return {**state, "status": "batch-busy"}
    return state


def _finish() -> dict[str, str | bool]:
    value = os.environ.get(session_review.BATCH_ENV)
    if not value:
        raise next_action.ActionableError(
            "finishはrun-skillが起動したバッチ内で実行する",
            next_action="振り返りを始める場合は `atk run-skill agent-toolkit:review-session --args batch` を実行する",
        )
    writer = session_review.BatchWriter(pathlib.Path(value))
    batch = writer.load()
    if batch.status in {session_review.BatchStatus.COMPLETED, session_review.BatchStatus.RESOLVED}:
        raise next_action.ActionableError(
            "確定済みバッチは更新できない",
            next_action="保存済みの実行記録で確定結果を確認する",
        )
    try:
        unfinished = session_review_analysis.unfinished(writer.path, batch)
    except FileNotFoundError as error:
        raise _AnalysisIncomplete(
            "バッチの分析記録が無い",
            next_action="同じバッチ内で `atk run-script session-review-state -- prepare-analysis` を実行する",
        ) from error
    if unfinished:
        raise _AnalysisIncomplete(
            "分析記録の行が未完了か欠落している対象: " + "、".join(unfinished),
            next_action=f"{session_review.batch_analysis_path(writer.path)}で対象の分析と記録を終えてからfinishを再実行する",
        )
    notes = session_review.resolve_report_notes(batch.report_notes)
    try:
        gap = add_reports.check_run_report_sync(notes, run_id=batch.run_id)
    except (OSError, ValueError, RuntimeError, filelock.Timeout, subprocess.SubprocessError) as error:
        writer.record_report_step("analysis-finish", {"notes": str(notes), "status": type(error).__name__})
        raise next_action.ActionableError(
            f"報告用UWIの保存を確認できない（{type(error).__name__}）",
            next_action=for_error(
                error,
                known=next_action.recover_from_failure(
                    component="報告用UWIの保存確認",
                    evidence="バッチの実行記録",
                    first_step="保存先の読み取り権限とロックの保持状況を確かめる",
                    retry="保存先を読み取れるようになってから同じバッチ内でfinishを再実行する",
                ),
            ),
        ) from error
    writer.record_report_step(
        "analysis-finish", {"notes": str(notes), "status": "report-committed" if gap is None else gap.reason}
    )
    if gap is not None:
        raise next_action.ActionableError(
            gap.reason,
            next_action="保存先を確認し、同じ実行IDの報告用UWIを保存・コミットしてからバッチ内でfinishを再実行する",
        )

    quality_preparation = next(
        (
            step
            for step in reversed((batch.model_extra or {}).get("report_steps", ()))
            if step.get("step") == "quality-prepared"
        ),
        None,
    )
    if quality_preparation is not None and not review_quality_sources.committed_report(
        notes, batch.run_id, quality_preparation.get("notes_revision")
    ):
        raise _AnalysisIncomplete(
            "準備した品質判定の添付がコミットされていない",
            next_action="品質判定を既存の報告用UWIへ添付し、同じバッチでfinishを実行する",
        )
    try:
        manifest = writer.analyze()
    except ValueError as error:
        writer.record_report_step("analysis-finish", {"status": "analysis-incomplete"})
        raise next_action.ActionableError(
            str(error),
            next_action=for_error(error, known="未準備・未確認の記録範囲を確かめ、準備と分析が終わってからfinishを実行する"),
        ) from error
    return {"run_id": manifest["run_id"], "analysis_succeeded": True}


def _decide_lines(prepared: dict[str, Any]) -> None:
    line_ids = run_skill_batch_lines.select([prepared], backlog=False, now=time.time())
    if not line_ids:
        return
    analysis = pathlib.Path(str(prepared["work_dir"])) / "lines.md"
    if missing := session_review_lines.undecided_in(analysis, line_ids):
        raise _AnalysisIncomplete(
            "改善点と振り返り候補の行に、採否が決まっていないものがある: " + "、".join(missing),
            next_action=f"{analysis}の表に採否と理由を書いてから、同じcompleteを再実行する",
        )
    session_review_lines.settle(analysis, line_ids, now=time.time())


def _parse_batch_time(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.UTC)


def _previous_batch_window_and_prepared(
    current_run_id: str, until: datetime.datetime
) -> tuple[datetime.datetime, list[dict[str, Any]]]:
    runs_dir = session_review.directory() / "runs"
    previous_completed: datetime.datetime | None = None
    past_prepared: list[dict[str, Any]] = []
    if runs_dir.is_dir():
        for path in sorted(runs_dir.glob("*.json")):
            try:
                other = session_review.BatchWriter(path).load()
            except OSError, ValueError:
                continue
            if other.run_id == current_run_id:
                continue
            past_prepared.extend(other.prepared)
            completed = (
                other.status in {session_review.BatchStatus.COMPLETED, session_review.BatchStatus.RESOLVED}
                or other.analysis_succeeded
            )
            if not completed:
                continue
            started = _parse_batch_time((other.model_extra or {}).get("started_at"))
            if started is not None and started <= until and (previous_completed is None or started > previous_completed):
                previous_completed = started
    since = previous_completed if previous_completed is not None else until - datetime.timedelta(days=7)
    return since, past_prepared


def _uwi_threads_for_batch(writer: session_review.BatchWriter) -> list[dict[str, Any]]:
    batch = writer.load()
    if not batch.report_notes:
        return []
    notes = session_review.resolve_report_notes(batch.report_notes)
    until = _parse_batch_time((batch.model_extra or {}).get("started_at")) or datetime.datetime.now(datetime.UTC)
    since, past_prepared = _previous_batch_window_and_prepared(batch.run_id, until)
    return session_review_uwi_threads.collect(notes, since=since, until=until, prepared=[*past_prepared, *batch.prepared])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="atk run-script session-review-state", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True, help="待ちの照会、範囲の成功確定、バッチ分析完了の記録。")
    show = commands.add_parser("show")
    show.add_argument(
        "--target", nargs=2, metavar=("HOST", "ID"), help="指定セッションの処理済み位置とバッチの所有を確認する。"
    )
    commands.add_parser("prepare-analysis", help="同じバッチの分析記録が無ければ雛形を作る。")
    commands.add_parser("finish", help="報告の保存を確かめ、バッチ分析の完了を記録する。範囲の確定は起動元が行う。")
    complete = commands.add_parser("complete")
    complete.add_argument("--prepared", required=True, metavar="PATH", help="成功したprepareの1行JSONを保存したファイル。")
    args = parser.parse_args(argv)
    try:
        if args.command == "show":
            if args.target is not None:
                result = _review_owner(*args.target)
            else:
                targets = session_review.pending()
                result = {"pending_count": len(targets), "targets": targets}
        elif args.command == "prepare-analysis":
            if not (value := os.environ.get(session_review.BATCH_ENV)):
                raise next_action.ActionableError(
                    "バッチのマニフェストが未指定",
                    next_action="同じバッチ内でprepare-analysisを実行する",
                )
            writer = session_review.BatchWriter(pathlib.Path(value))
            result = {"batch_analysis": str(session_review_analysis.ensure(writer, uwi_threads=_uwi_threads_for_batch(writer)))}
        elif args.command == "complete":
            prepared = session_review.read(pathlib.Path(args.prepared))
            _decide_lines(prepared)
            result = session_review.complete(prepared)
            try:
                session_review.sweep_reviewed(now=time.time())
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(
                    f"警告: 処理済み範囲の回収を保留: {error}。保存物の内容とアクセス権を確かめ、"
                    "原因を直して atk run-script session-review-state -- complete "
                    "--prepared <元の準備結果の絶対パス> を再実行する",
                    file=sys.stderr,
                )
        else:
            result = _finish()
    except next_action.ActionableError as error:
        print(f"失敗: {error.message}", file=sys.stderr)
        return 1 if isinstance(error, _AnalysisIncomplete) else 2
    except (OSError, ValueError, KeyError, TypeError) as error:
        recovery = {
            "show": "振り返りの記録と、--targetを指定した場合はホスト名と会話IDを確認してshowを再実行する",
            "prepare-analysis": "バッチのマニフェストと保存先のアクセス権を確認し、同じバッチでprepare-analysisを再実行する",
            "finish": "バッチの実行記録を確認し、読めない場合はログを保全して起動元へ返す",
            "complete": "--preparedの準備結果と元記録を確認し、成功した準備結果で再実行する",
        }[args.command]
        print(f"失敗: {error}\n次の操作: {recovery}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
