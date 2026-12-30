from __future__ import annotations

import logging
import os
import pathlib
import time
from typing import Any, NotRequired, TypedDict
lazy import argparse
lazy import datetime
lazy import hashlib
lazy import subprocess
lazy from collections.abc import Callable

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import (
    config_settings,
    git_sync,
    outcome,
    research_sources,
    run_skill_batch_evidence,
    run_skill_batch_failures,
    run_skill_batch_targets,
    run_skill_weekly_result,
    weekly_account,
    weekly_schedule,
)
lazy from agent_toolkit._atk.wi import add, repo, sync
lazy from agent_toolkit._atk.wi.constants import (
    WI_TYPE_UWI,
)
lazy from agent_toolkit._common import (
    private_notes,
    session_review,
    weekly_work,
)
lazy from agent_toolkit._common.diagnostic_redaction import redact_secrets
lazy from agent_toolkit._common.next_action import for_error

_LOG = logging.getLogger(__name__)


def weekly_auto_start_due(work: str, *, now: float) -> bool:
    if not weekly_schedule.enabled(work) or session_review.consultation_open():
        return False
    slot = weekly_schedule.latest_scheduled_slot(datetime.datetime.fromtimestamp(now, datetime.UTC))
    if slot is None:
        return False
    if completed := weekly_schedule.completed_slot(work, slot):
        if work == "research":
            research_sources.commit_positions(completed)
        return False
    record = weekly_schedule.read_record(work)
    if weekly_work.DEFINITIONS[work].failure_policy == "count-failures":
        return not weekly_schedule.retry_waiting(record, weekly_schedule.slot_id(work, slot), now=now)
    key = record.get("failure_key")
    if not isinstance(key, str) or record.get("report_synced") is False:
        return True
    version = run_skill_batch_evidence.plugin_version(run_skill_batch_failures.PLUGIN_ROOT)
    return not run_skill_batch_failures.failure_blocks(key, same_version=record.get("failure_version") == version)


def _receive_latest() -> bool:
    notes = private_notes.default_private_notes()
    try:
        if notes.is_dir() and git_sync.sharing_target(notes) is not None:
            with sync.repo_lock(notes):
                sync.pull_remote(notes)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        outcome.report_warning(
            f"ほかの端末での変更を取り込めないため、この端末にある内容で週次の作業を始める: {redact_secrets(str(error))}",
            next_action=for_error(error, hint="続く時は`atk wi pull`で原因を確かめる"),
        )
    return True


class _WeeklyRun(TypedDict):
    slot: str
    started_at: str
    completed_slot: NotRequired[str]
    failures: NotRequired[int]
    failure_reported: NotRequired[bool]
    failed_at: NotRequired[str]
    failure_stage: NotRequired[str]
    failure_key: NotRequired[str]
    failure_version: NotRequired[str]
    failure_source: NotRequired[run_skill_batch_evidence.PluginSource]
    failure_diagnostics: NotRequired[run_skill_batch_evidence.MetaDiagnostics]
    exit_code: NotRequired[int]
    report_synced: NotRequired[bool]


def run(work: str, args: argparse.Namespace, execute: Callable[[argparse.Namespace], int], *, manual: bool) -> int:
    if not manual:
        confirmed = True
        if (
            not weekly_auto_start_due(work, now=time.time())
            or not (confirmed := weekly_account.confirm_current_account())
            or not _receive_latest()
            or not weekly_auto_start_due(work, now=time.time())
        ):
            session_review.launch_result()
            return int(not confirmed)
    previous = weekly_schedule.read_record(work)
    start = weekly_schedule.record_path(work)
    definition = weekly_work.DEFINITIONS[work]
    trigger = "手動" if manual else "週次の予定"
    if definition.failure_policy == "sync-before-start" and previous.get("report_synced") is False:
        session_review.launch_result()
        if not _save_meta_failure(start, previous):
            outcome.report_failure(
                "前回のメタ分析の失敗報告を同期できないため、今回は起動していない",
                next_action="起票元のWI保存先とGit同期の診断を直し、同じメタ分析を再実行する",
            )
            return 1
        if not manual:
            return 0
    if getattr(args, "resume_record", None) is not None:
        if definition.require_saved_result:
            return run_skill_weekly_result.resume(
                definition, args, execute, lambda work, row, step, rc: _weekly_failed(work, row, step, rc, trigger=trigger)
            )
        slot = getattr(args.resume_record, "weekly_slot", None) or previous.get("slot")
        if not isinstance(slot, str):
            return execute(args)
        args.weekly_slot = slot
        resumed: dict[str, Any] = (
            previous
            if previous.get("slot") == slot
            else {"slot": slot, "started_at": datetime.datetime.fromtimestamp(time.time()).astimezone().isoformat()}
        )
        detail = None
        try:
            code = execute(args)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            detail, code = _logged_failure(definition, error), 1
        return _settle(
            definition,
            args,
            resumed,
            code=code,
            stage="execution",
            detail=detail,
            report_target=args.target_repo,
            trigger=trigger,
        )
    work_dir = getattr(args, "work_dir", None)
    if manual:
        latest = weekly_schedule.manual_slot(datetime.datetime.fromtimestamp(time.time(), datetime.UTC))
        if completed := weekly_schedule.completed_slot(work, latest):
            if work == "research":
                research_sources.commit_positions(completed)
            session_review.launch_result()
            outcome.report_success(
                f"{definition.title}の最新の回（{completed}）は"
                "結果のUWIが保存済みのため実行しなかった。次の回が始まってから実行してください"
            )
            return 0
        work_dir = (
            pathlib.Path(os.path.expanduser(work_dir))
            if work_dir is not None
            else repo.resolve_local_worktree(args.target_repo)
        )
        if not work_dir.is_absolute() or not work_dir.is_dir():
            outcome.report_failure(
                f"{definition.title}の実行cwdには実在する絶対ディレクトリが必要",
                next_action="--work-dirに実在する絶対ディレクトリを指定するか、Git作業ツリー内から起動する",
                check=Check.MISTAKE,
            )
            return 2
    now = datetime.datetime.fromtimestamp(time.time(), datetime.UTC)
    slot = weekly_schedule.manual_slot(now) if manual else weekly_schedule.latest_scheduled_slot(now)
    if slot is None:
        session_review.launch_result()
        return 0
    identifier = weekly_schedule.slot_id(work, slot)
    record: _WeeklyRun = {"slot": identifier, "started_at": now.astimezone().isoformat()}
    if definition.failure_policy == "count-failures" and previous.get("slot") == identifier:
        if "failures" in previous:
            record["failures"] = previous["failures"]
        if "failure_reported" in previous:
            record["failure_reported"] = previous["failure_reported"]
        if "failed_at" in previous:
            record["failed_at"] = previous["failed_at"]
        if "failure_stage" in previous:
            record["failure_stage"] = previous["failure_stage"]
    if previous.get("completed_slot"):
        record["completed_slot"] = previous["completed_slot"]
    args.weekly_slot = identifier
    weekly_schedule.write_record(work, dict(record))
    session_review.launch_result()
    stage = "worktree"
    detail = None
    report_target = None
    try:
        research_repo = None
        if work == "research":
            targets = research_sources.repositories()
            for target, settings in targets.items():
                if (path := settings.get("path")) and pathlib.Path(path).is_dir():
                    research_repo = target
                    if work_dir is None:
                        work_dir = pathlib.Path(path)
                    break
            if research_repo is None:
                if work_dir is None or not targets:
                    raise ValueError(
                        Check.MISTAKE.explain("外部情報の調査には `atk config repos` で登録したGit作業ツリーが必要")
                    )
                research_repo = next(iter(targets))
        if work_dir is None:
            source = repo.resolve_repo_id_or_raise(research_repo or run_skill_batch_failures.plugin_repository())
            registered = config_settings.repository_settings(check_paths=False).get(source)
            path = None if registered is None else registered.get("path")
            if path is None or not (work_dir := pathlib.Path(path)).is_dir():
                work_dir = run_skill_batch_failures.PLUGIN_ROOT
                if definition.failure_policy == "sync-before-start":
                    try:
                        work_dir = run_skill_batch_targets.batch_work_dir(work_dir, private_notes.default_private_notes())
                    except ValueError as error:
                        raise ValueError(
                            Check.MISTAKE.explain(
                                f"{definition.title}のGit作業ツリーを `atk config repos` で登録する: {source}"
                            )
                        ) from error
        stage = "queue"
        args.target_repo = report_target = (
            run_skill_batch_targets.meta_report_target(now=now)
            if research_repo is None
            else repo.resolve_repo_id_or_raise(research_repo)
        )
        args.work_dir = str(work_dir)
        stage = "execution"
        code = execute(args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        detail = _logged_failure(definition, error)
        code = 1
    return _settle(
        definition, args, dict(record), code=code, stage=stage, detail=detail, report_target=report_target, trigger=trigger
    )


def _logged_failure(definition: weekly_work.WeeklyWork, error: Exception) -> str:
    _LOG.error("%sを完了できなかった: %s", definition.title, redact_secrets(str(error)))
    return str(error)


def _settle(
    definition: weekly_work.WeeklyWork,
    args: argparse.Namespace,
    record: dict[str, Any],
    *,
    code: int,
    stage: str,
    detail: str | None,
    report_target: str | None,
    trigger: str,
) -> int:
    work, identifier = definition.mode, record["slot"]
    failure_stage, _, failure_detail = (getattr(args, "batch_failure", None) or "").partition(":")
    stage = failure_stage or f"{stage}-{code}"
    if not code and definition.require_saved_result and not run_skill_weekly_result.result_saved(definition, identifier, args):
        stage, code = "result-uwi", 1
    current = weekly_schedule.read_record(work).get("slot") in (None, identifier)
    if not code:
        if work == "research":
            research_sources.commit_positions(identifier)
        if current:
            weekly_schedule.write_record(
                work, {"slot": identifier, "started_at": record.get("started_at"), "completed_slot": identifier}
            )
        if definition.require_saved_result:
            run_skill_weekly_result.finish(args, identifier)
        return code
    if not current:
        return code
    if definition.failure_policy == "count-failures":
        _weekly_failed(definition, record, stage, code, trigger=trigger)
        return code
    evidence = run_skill_batch_evidence.meta_failure_evidence(
        run_skill_batch_failures.PLUGIN_ROOT,
        stage=stage,
        detail=detail or failure_detail.strip(),
        log_path=getattr(args, "log_path", None),
        report_target=report_target,
    )
    record.update(
        failure_version=evidence["failure_version"],
        failure_source=evidence["failure_source"],
        failure_diagnostics=evidence["failure_diagnostics"],
        failure_key=hashlib.sha256(f"meta:{stage}".encode()).hexdigest(),
        failure_stage=stage,
        exit_code=code,
        report_synced=False,
    )
    weekly_schedule.write_record(work, record)
    _save_meta_failure(weekly_schedule.record_path(work), record)
    return code


def _weekly_failed(definition: weekly_work.WeeklyWork, record: dict[str, Any], stage: str, code: int, *, trigger: str) -> None:
    failures = int(record.get("failures", 0)) + 1
    record.update(
        failures=failures,
        failed_at=datetime.datetime.fromtimestamp(time.time()).astimezone().isoformat(),
        failure_stage=stage,
    )
    if failures >= weekly_schedule.RESEARCH_FAILURE_REPORT_THRESHOLD and not record.get("failure_reported"):
        try:
            add.add_entries(
                private_notes.default_private_notes(),
                messages=[
                    "---\nrun_skill_report: true\n---\n\n"
                    f"# 報告: {definition.title}（{record['slot']}）が{failures}回続けて失敗した\n\n"
                    f"今回は{trigger}で`atk run-skill`が起動しましたが、正常に終了しませんでした。"
                    "自動起動が有効で結果を確認できない場合は、同じ回を1日1回、自動で再実行します。\n\n"
                    f"最後に失敗した段階は `{stage}`、終了コードは{code}です。"
                    "実行元のagent-toolkitの状態ディレクトリにあるrun-skillのログで原因を確認できます。\n\n"
                    f"最新回を手動で実行する場合: `atk run-skill --args {definition.mode} review-session`\n"
                ],
                target_repo=run_skill_batch_failures.plugin_repository(),
                source="run-skill",
                scope=definition.scope,
                entry_type=WI_TYPE_UWI,
                question_type="report",
                now=datetime.datetime.now(datetime.UTC),
            )
            record["failure_reported"] = True
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            _LOG.error("%sの失敗を報告できない。次の失敗で再試行する: %s", definition.title, redact_secrets(str(error)))
    weekly_schedule.write_record(definition.mode, record)


def _save_meta_failure(start: pathlib.Path, record: dict[str, Any]) -> bool:
    saved = run_skill_batch_failures.save_failure_report(
        record["failure_key"], lambda: run_skill_batch_evidence.meta_failure_message(record)
    )
    if saved:
        session_review.write(start, {**record, "report_synced": True})
    return saved
