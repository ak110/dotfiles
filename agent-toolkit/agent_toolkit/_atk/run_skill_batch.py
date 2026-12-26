from __future__ import annotations

import contextlib
import logging
import os
import pathlib
import socket
import sys
import time
from collections.abc import Generator
from typing import Any, NotRequired, TypedDict
lazy import argparse
lazy import io
lazy import json
lazy import sqlite3
lazy import subprocess
lazy import uuid
lazy from collections.abc import Callable

lazy import filelock
lazy import psutil

from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import (
    config,
    managed_temp,
    outcome,
    run_script,
    run_skill_batch_evidence,
    run_skill_batch_failures,
    run_skill_batch_finalize,
    run_skill_batch_interruption,
    run_skill_batch_lines,
    run_skill_batch_records,
    run_skill_batch_targets,
    run_skill_state,
    run_skill_weekly,
    weekly_schedule,
)
lazy from agent_toolkit._atk.managed_temp import paths as managed_temp_paths
lazy from agent_toolkit._atk.managed_temp.sweep_lock import sweep_access
lazy from agent_toolkit._atk.wi import add
lazy from agent_toolkit._common import (
    automated_prompt,
    display_time,
    private_notes,
    session_activity,
    session_registry,
    session_review,
    session_review_lines,
    session_review_preparation,
    session_review_storage,
    skill_modes,
)

_LOG = logging.getLogger(__name__)
_PREPARE_TEMP_PREFIX = "review-batch"


class _Prepared(TypedDict):
    work_dir: str
    scope_path: str
    unconfirmed_scope: NotRequired[list[dict[str, Any]]]
    recovered_record_lines: NotRequired[list[dict[str, Any]]]
    partial_analysis: NotRequired[bool]
    host: NotRequired[str]
    session_id: NotRequired[str]
    generation: NotRequired[str]
    bundle_scope_path: NotRequired[str]
    prepared_at: NotRequired[str]


def _prepare(target: session_review_storage.PendingTarget) -> _Prepared | None:
    if session_activity.review_activity({target["session_id"]}).has_activity:
        return None
    arguments = run_skill_batch_records.prepare_arguments(target)
    if target.get("target_repo") and (cwd := target.get("cwd")) and pathlib.Path(cwd).is_dir():
        arguments.extend(["--target-repo", cwd])
    previous = session_review.previous_scope(target)
    if previous is not None:
        arguments.extend(["--after", str(previous)])
    try:
        work_dir = managed_temp.create_managed_temp(_PREPARE_TEMP_PREFIX)
        (work_dir / managed_temp.OWNER_FILE).write_text(managed_temp.owner_token(), encoding="ascii")
    except managed_temp.ManagedTempError as error:
        raise ValueError(str(error)) from error
    arguments.extend(["--work-dir", str(work_dir)])
    output = io.StringIO()
    diagnostics = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(diagnostics):
        code = run_script.dispatch(argparse.Namespace(script_name="session-review-prepare", script_args=arguments))
    if code:
        detail = "\n".join(part for part in (diagnostics.getvalue().strip(), output.getvalue().strip()) if part)
        raise ValueError(f"prepareが終了{code}: {detail}")
    if diagnostics.getvalue():
        print(diagnostics.getvalue(), end="", file=sys.stderr)
    prepared: _Prepared = json.loads(output.getvalue())
    prepared["partial_analysis"] = bool(prepared.get("unconfirmed_scope")) or any(
        item.get("method") == "joined-fragment-lost" for item in prepared.get("recovered_record_lines", [])
    )
    if prepared["partial_analysis"]:
        scope = session_review.read(pathlib.Path(prepared["scope_path"]))
        scope.update(
            partial_analysis=True,
            unconfirmed_scope=prepared.get("unconfirmed_scope", []),
            recovered_record_lines=prepared.get("recovered_record_lines", []),
        )
        for event in prepared.get("unconfirmed_scope", []):
            if event.get("kind") == "record-gap" and event.get("record") in scope["records"]:
                entry = scope["records"][event["record"]]

                entry["observed_through_line"] = max(entry.get("observed_through_line", entry["through_line"]), event["line"])
        session_review.write(pathlib.Path(prepared["scope_path"]), scope)

    prepared.update(host=target["host"], session_id=target["session_id"], generation=target["generation"])
    return prepared


def execution_live(manifest: dict[str, Any]) -> bool:
    stable = manifest.get("process_identities", [])
    processes = manifest.get("processes", [])
    if any(
        session_registry.ProcessIdentity.from_payload(raw, stable=stable[index] if index < len(stable) else None).exists()
        for index, raw in enumerate(processes)
    ):
        return True
    record = run_skill_state.load_if_present(manifest.get("run_id", ""))
    if record is not None and record.executor is not None and record.executor.exists():
        return True
    if processes and (record is None or record.status != "running"):
        return False
    return _unrecorded_executor_live(manifest)


def _unrecorded_executor_live(manifest: dict[str, Any]) -> bool:
    run_id = manifest.get("run_id", "")
    path = manifest["manifest_path"]
    username = psutil.Process().username()
    for process in psutil.process_iter():
        try:
            if (
                process.username() == username
                and any(
                    automated_prompt.carries_batch_run(part, run_id) or automated_prompt.carries_legacy_batch(part, path)
                    for part in process.cmdline()
                )
                and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
            ):
                return True
        except psutil.NoSuchProcess, psutil.ZombieProcess:
            continue
        except psutil.AccessDenied:
            continue
    return False


@contextlib.contextmanager
def launch_access(path: pathlib.Path) -> Generator[bool]:
    with contextlib.ExitStack() as locks:
        manifest = session_review.read(path)
        if any(item.get("work_dir") for item in manifest["prepared"]) and not locks.enter_context(
            sweep_access(managed_temp_paths.temp_root(), managed_temp_paths.state_root(create=False))
        ):
            yield False
            return
        try:
            locks.enter_context(session_review.locked(timeout=0))
        except filelock.Timeout:
            yield False
            return
        _pin_prepared(session_review.read(path))
        yield True


def record_executor(args: argparse.Namespace, pid: int) -> None:
    value = getattr(args, "batch_manifest", None)
    if value is None:
        return
    path = pathlib.Path(value)
    identity = session_registry.ProcessIdentity.of(pid)
    if identity is not None:
        writer = session_review.BatchWriter(path)
        _pin_prepared(writer.load().model_dump(mode="json", exclude_unset=True), executor=identity)
        writer.attach(identity)


def _pin_prepared(manifest: dict[str, Any], *, executor: session_registry.ProcessIdentity | None = None) -> None:
    token = managed_temp.owner_token(executor)
    for prepared in manifest["prepared"]:
        if not (value := prepared.get("work_dir")):
            continue
        path = pathlib.Path(value)
        dedicated = path.parent == managed_temp.temp_root_path() and path.name.startswith(f"{_PREPARE_TEMP_PREFIX}-")
        legacy = path.parent.parent == managed_temp.temp_root_path() and path.name.startswith("session-review-")
        if not dedicated and not legacy:
            continue
        try:
            scope = managed_temp.contained_target(path / "bundle/scope.json")
            if not scope.is_file():
                raise ValueError(f"準備資料が見つからない: {path}。元の記録を確かめ、新しいバッチとして準備し直してください")
            directory = path
            if executor is not None:
                directory = managed_temp.create_session_temp("review-batch-owner", path.parent) if legacy else scope.parent
            owner = managed_temp.contained_target(directory / managed_temp.OWNER_FILE)
            owner.write_text(token, encoding="ascii")
        except managed_temp.ManagedTempError as error:
            raise ValueError(str(error)) from error


def dispatch(args: argparse.Namespace, execute: Callable[[argparse.Namespace], int]) -> int:
    if args.timeout <= 0 and getattr(args, "resume_record", None) is None:
        outcome.report_failure(
            "--timeoutは正の秒数で指定する", next_action="--timeoutを省略するか正の秒数で再実行する", check=Check.MISTAKE
        )
        return 2

    manual = not os.environ.get(session_review.LAUNCH_ENV) and not getattr(args, "scheduled", False)
    weekly = weekly_schedule.work_of_scope(skill_modes.invocation_scope(args.skill, args.args))
    if not manual and weekly is None and config.resolve_mutable_setting("session_review_auto_start") == "false":
        session_review.launch_result()
        return 0
    root = session_review.directory()
    root.mkdir(parents=True, exist_ok=True)
    try:
        with filelock.FileLock(str(root / "batch.lock"), timeout=0):
            if weekly is not None:
                return run_skill_weekly.run(weekly, args, execute, manual=manual)
            session_review.sweep(now=time.time())
            if getattr(args, "resume_record", None) is not None:
                return _resume_batch(args, execute)
            return _run_batches(args, execute, manual=manual)
    except filelock.Timeout:
        session_review.launch_result()
        print(
            "同じOSアカウントで振り返りのbatchかmetaが実行中。既存の実行が終わってから再実行する。",
            file=sys.stderr,
        )
        return 1


def _finish_batch(manifest: dict[str, Any], path: pathlib.Path) -> int:
    diagnostics: run_skill_batch_failures.FailureDiagnostics | None = None
    try:
        notes = session_review.resolve_report_notes(manifest.get("report_notes"))
        gap = add.check_run_report_sync(notes, run_id=manifest["run_id"], sync_report=True)
        session_review.BatchWriter(path).record_report_step(
            "batch-finish",
            {"notes": str(notes), "status": "report-committed" if gap is None else gap.reason},
        )
        if gap is not None:
            diagnostics = {"report_sync": {"reason": gap.reason, **gap.detail}}
            raise ValueError(f"report-unsynced: 報告用UWIが手元でコミット済みと確認できない（{gap.reason}）")
        return run_skill_batch_finalize.complete_batch(manifest, path)
    except filelock.Timeout as error:
        return run_skill_batch_finalize.finish_deferred(manifest, path, error)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        reason = f"finish: {error}"
        run_skill_batch_failures.fail_batch(manifest, path, reason, diagnostics=diagnostics)
        outcome.report_failure(
            f"{reason}（実行記録: {path}）",
            next_action=for_error(
                error,
                hint="分析完了と、報告用UWIが手元のprivate-notesでコミット済みかを確認し、"
                f"必要なら atk run-skill --resume {manifest['run_id']} で再開する",
            ),
        )
        return 1


def _resume_batch(args: argparse.Namespace, execute: Callable[[argparse.Namespace], int]) -> int:
    path = session_review.directory() / "runs" / f"{args.run_id}.json"
    manifest = session_review.BatchWriter(path).load().model_dump(mode="json", exclude_unset=True)
    if str(path) != args.batch_manifest or manifest.get("run_id") != args.run_id:
        outcome.report_failure(
            "再開するバッチの実行識別子と保存先が一致しない", next_action="元のバッチ実行記録を確認する", check=Check.MISTAKE
        )
        return 2
    session_review.launch_result(manifest=path)
    if manifest["status"] in {"completed", "resolved"}:
        run_skill_state.mark_completed(args.run_id)
        outcome.report_success(f"既に完了したバッチ: {path}")
        return 0
    if execution_live(manifest):
        outcome.report_warning("振り返りの子が実行中", next_action="終了後に同じ実行を再開する")
        return 1
    try:
        if (finished := run_skill_batch_finalize.resume_finished_analysis(manifest, path)) is not None:
            return finished
        if any(prepared.get("work_dir") for prepared in manifest["prepared"]):
            with sweep_access(managed_temp_paths.temp_root(), managed_temp_paths.state_root(create=False)) as locked:
                if not locked:
                    outcome.report_failure(
                        "準備資料の領域を掃引中",
                        next_action=f"掃引が終わってから atk run-skill --resume {manifest['run_id']} で再開する",
                    )
                    return 1
                _pin_prepared(manifest)
        if manifest["status"] == session_review.BatchStatus.USAGE_LIMIT_PAUSED:
            args.resume_usage_limited = True
        code = execute(args)
        if getattr(args, "batch_launch_deferred", False):
            return code
        manifest = session_review.read(path)
        if code:
            if _pause_for_usage_limit(args, path, code):
                return code
            run_skill_batch_failures.fail_batch(
                manifest,
                path,
                getattr(args, "batch_failure", None) or f"run-skill-exit-{code}: 元のバッチの再開が完了しなかった",
                exit_code=code,
            )
            return code
        return _finish_batch(manifest, path)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        run_skill_batch_failures.fail_batch(manifest, path, f"prepare-or-state: {error}")
        return 1


def _pause_for_usage_limit(args: argparse.Namespace, path: pathlib.Path, code: int) -> bool:
    if (resume_at := getattr(args, "batch_usage_resume_at", None)) is None:
        return False
    session_review.BatchWriter(path).pause_for_usage_limit(resume_at, code)
    return True


_INTERRUPTED_REASON = "interrupted: 実行プロセスが終了し成功を確認できない"


def _resume_args(args: argparse.Namespace, path: pathlib.Path, record: run_skill_state.RunRecord) -> argparse.Namespace:
    resumed = argparse.Namespace(**vars(args))
    resumed.skill, resumed.args = record.input.skill, record.input.arguments
    resumed.target_repo = record.input.target_repo or str(record.work_dir)
    resumed.work_dir = str(record.work_dir) if record.input.target_repo is not None else None
    resumed.timeout, resumed.run_id = record.remaining, record.input.run_id
    resumed.batch_manifest, resumed.resume_record = str(path), record
    return resumed


def _run_batches(args: argparse.Namespace, execute: Callable[[argparse.Namespace], int], *, manual: bool) -> int:
    runs = session_review.directory() / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    for path in sorted(runs.glob("*.json")):
        old = session_review.BatchWriter(path).load().model_dump(mode="json", exclude_unset=True)
        if old["status"] in {"completed", "resolved"}:
            continue
        if old["status"] == session_review.BatchStatus.USAGE_LIMIT_PAUSED:
            if time.time() < old["usage_resume_at"]:
                session_review.launch_result()
                if manual:
                    print(
                        f"利用上限の解除待ち: {display_time.format_display_time(old['usage_resume_at'])}。"
                        f"明示的に試す場合は `atk run-skill --resume {old['run_id']}` を実行してください。",
                        file=sys.stderr,
                    )
                return 0
            record = run_skill_state.load(old["run_id"])
            return _resume_batch(_resume_args(args, path, record), execute)
        if old["status"] == "running" and execution_live(old):
            session_review.launch_result()
            return 1
        if (finished := run_skill_batch_finalize.resume_finished_analysis(old, path)) is not None:
            if finished:
                return finished
            continue
        if (
            old["status"] == "running"
            and (record := run_skill_state.load_if_present(old["run_id"])) is not None
            and record.launch_deferred
        ):
            return _resume_batch(_resume_args(args, path, record), execute)
        interrupted = old["status"] == "running" and not old.get("error")
        if interrupted:
            old = run_skill_batch_interruption.judge(path)
        earlier = run_skill_batch_interruption.earlier_runs(runs, old) if interrupted else []
        if interrupted and not earlier:
            session_review.BatchWriter(path).retry_interrupted(_INTERRUPTED_REASON)
            print(f"実行プロセスが終了した振り返りを再試行の対象へ戻した: {path}", file=sys.stderr)
        elif (
            old["status"] == "running"
            or any(
                item.get("failure_unreported") and item.get("failure_key") == old.get("failure_key")
                for item in session_review.pending()
            )
            or old.get("failure_key") is not None
            and old["failure_key"] == run_skill_batch_failures.unreported_lines_failure()
        ):
            diagnostics: run_skill_batch_failures.FailureDiagnostics | None = (
                {"interruptions": [run_skill_batch_evidence.interruption(item) for item in [*earlier, old]]}
                if interrupted
                else None
            )
            run_skill_batch_failures.fail_batch(old, path, old.get("error", _INTERRUPTED_REASON), diagnostics=diagnostics)
            session_review.launch_result(manifest=path)
            return 1
    attempted: set[str] = set()
    prepare_failed = False
    backlog = lines_failed = False
    if manual or session_review.auto_start_due(now=time.time()):
        try:
            backlog = _collect_lines(manual=manual)
        except OSError, ValueError, KeyError, TypeError, sqlite3.Error:
            _LOG.exception("process-loopの改善点の行を集められない。原因を直すまで、ほかの会話だけを振り返る")
            lines_failed = True
    while (targets := run_skill_batch_targets.eligible_targets(manual=manual, attempted=attempted)) or backlog:
        if not manual and not session_review.auto_start_due(now=time.time()):
            break
        attempted.update(target["key"] for target in targets)
        target_repo, cwd = run_skill_batch_targets.report_target(targets)
        run_id = uuid.uuid4().hex
        path = runs / f"{run_id}.json"
        launcher = session_registry.ProcessIdentity.of(os.getpid())
        initial: session_review_storage.BatchInput = {
            "run_id": run_id,
            "report_notes": str(private_notes.default_private_notes().resolve()),
            "manifest_path": str(path),
            "status": "running",
            "started_at": session_review.timestamp(),
            "hostname": socket.gethostname(),
            "launcher": launcher.payload() if launcher is not None else None,
            "launch_id": os.environ.get(session_review.LAUNCH_ENV),
            "targets": targets,
            "target_repo": target_repo,
            "prepared": [],
        }
        writer = session_review.BatchWriter(path)
        manifest = writer.create(initial)
        session_review.launch_result(manifest=path)
        try:
            prepared_items: list[tuple[str, _Prepared]] = []
            try:
                with session_review_preparation.batch():
                    prepared_items, failed, deferred = _prepare_targets(targets)
            except session_review_preparation.LedgerSaveError:
                for _, prepared in prepared_items:
                    with contextlib.suppress(managed_temp.ManagedTempError):
                        managed_temp.cleanup_managed_temp(prepared["work_dir"])
                prepared_items, failed, deferred = _prepare_targets(targets)
            for target_key, prepared in prepared_items:
                scope_path = runs / f"{run_id}-{target_key}.scope"
                session_review.write(scope_path, session_review.read(pathlib.Path(prepared["scope_path"])))
                prepared["bundle_scope_path"] = prepared["scope_path"]
                prepared["scope_path"] = str(scope_path)
                prepared["prepared_at"] = session_review.timestamp()
                manifest = writer.prepare(dict(prepared))
            line_ids = run_skill_batch_lines.select(manifest.get("prepared", []), backlog=backlog, now=time.time())
            backlog = False
            if line_ids:
                manifest = writer.add_lines(line_ids)
            if failed:
                prepare_failed = True
                run_skill_batch_failures.fail_preparation(runs, target_repo, failed)
            if failed or deferred:
                omitted = deferred | {target["key"] for target, _ in failed}
                manifest = writer.select([target for target in targets if target["key"] not in omitted], target_repo)
                if not line_ids and not any(not target.get("review_batch") for target in manifest["targets"]):
                    writer.resolve()
                    for _, prepared in prepared_items:
                        with contextlib.suppress(managed_temp.ManagedTempError, OSError):
                            managed_temp.cleanup_managed_temp(prepared["work_dir"])
                    continue

                target_repo, cwd = run_skill_batch_targets.report_target(manifest["targets"])
                manifest = writer.select(manifest["targets"], target_repo)
            if not manifest["targets"] and not line_ids:
                writer.resolve()
                continue
            run_args = argparse.Namespace(**vars(args))
            run_args.target_repo = target_repo
            run_args.work_dir = str(run_skill_batch_targets.batch_work_dir(cwd, pathlib.Path(manifest["report_notes"])))
            run_args.batch_manifest, run_args.run_id = str(path), run_id
            code = execute(run_args)
            if getattr(run_args, "batch_launch_deferred", False):
                return code
            manifest = session_review.read(path)
            if code:
                if _pause_for_usage_limit(run_args, path, code):
                    return code
                run_skill_batch_failures.fail_batch(
                    manifest,
                    path,
                    getattr(run_args, "batch_failure", None)
                    or f"run-skill-exit-{code}: 振り返りを完了できなかった。run-skillのログで原因を確認する",
                    exit_code=code,
                )
                return code
            if code := _finish_batch(manifest, path):
                return code
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            run_skill_batch_failures.fail_batch(manifest, path, f"prepare-or-state: {error}")
            return 1
    if lines_failed and not attempted:
        return 1
    session_review.launch_result()
    return 1 if prepare_failed or lines_failed else 0


def _collect_lines(*, manual: bool) -> bool:
    if not manual and run_skill_batch_failures.lines_blocked():
        return False
    run_skill_batch_lines.collect(now=time.time())
    return bool(session_review_lines.undecided(session_review_lines.load()))


def _prepare_targets(
    targets: list[session_review_storage.PendingTarget],
) -> tuple[list[tuple[str, _Prepared]], list[tuple[session_review_storage.PendingTarget, str]], set[str]]:
    prepared_items: list[tuple[str, _Prepared]] = []
    failed: list[tuple[session_review_storage.PendingTarget, str]] = []
    deferred: set[str] = set()
    for target in targets:
        try:
            prepared = _prepare(target)
        except ValueError as error:
            failed.append((target, str(error)))
            continue
        if prepared is None:
            deferred.add(target["key"])
            continue
        prepared_items.append((target["key"], prepared))
    return prepared_items, failed, deferred
