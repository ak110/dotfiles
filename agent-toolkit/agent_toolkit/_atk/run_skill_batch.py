"""run-skillの非同期振り返り向け前後処理。モデル起動はrun_skillへ委ねる。"""

from __future__ import annotations

import contextlib
import logging
import os
import pathlib
import socket
import sys
import time
from collections.abc import Generator, Mapping, Sequence
from typing import Any, NotRequired, TypedDict
lazy import argparse
lazy import collections
lazy import datetime
lazy import hashlib
lazy import io
lazy import json
lazy import re
lazy import subprocess
lazy import uuid
lazy from collections.abc import Callable

lazy import filelock
lazy import psutil

from agent_toolkit._common import plugin_manifest
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import (
    config,
    config_settings,
    managed_temp,
    outcome,
    research_sources,
    run_script,
    run_skill_batch_evidence,
    run_skill_batch_finalize,
    run_skill_batch_interruption,
    run_skill_batch_records,
    run_skill_state,
    run_skill_weekly_result,
    weekly_account,
    weekly_schedule,
)
lazy from agent_toolkit._atk.managed_temp import paths as managed_temp_paths
lazy from agent_toolkit._atk.managed_temp.sweep_lock import sweep_access
lazy from agent_toolkit._atk.wi import add, frontmatter, layout, repo, sync, uwi_scan, uwi_thread
lazy from agent_toolkit._atk.wi.constants import (
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
)
lazy from agent_toolkit._common import (
    automated_prompt,
    display_time,
    markdown_headings,
    private_notes,
    session_activity,
    session_registry,
    session_review,
    session_review_preparation,
    session_review_storage,
    skill_modes,
    weekly_work,
)
lazy from agent_toolkit._common.diagnostic_redaction import redact_secrets
lazy from agent_toolkit._common.quotation_heading import QUOTATION_HEADING
lazy from agent_toolkit._common.wi_layout import DATED_NAME
lazy from agent_toolkit._git import command as git_command

_LOG = logging.getLogger(__name__)
PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]
_PREPARE_TEMP_PREFIX = "review-batch"


_FAILURE_SOURCE = "session-review"
"""失敗報告AWIの由来。失敗キーによる旧保存記録の抑止も維持する。"""

_ACTIVE_FAILURE_STATES = frozenset({WI_STATE_INBOX, WI_STATE_PROCESSING, WI_STATE_HOLD})
"""失敗報告AWIが未完了で、同じ原因の対象の自動再試行を止める状態。"""


def _failure_entry(failure_key: str, states: frozenset[str]) -> tuple[pathlib.Path, dict[str, Any]] | None:
    """同じ原因の失敗報告AWIを指定状態から返す。"""
    root = private_notes.default_private_notes()
    for path in layout.iter_entry_paths(root):
        if path.is_file():
            parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
            if parsed is not None:
                data, _body = parsed
                if (
                    data.get("type") == WI_TYPE_AWI
                    and data.get("session_review_failure_key") == failure_key
                    and data.get("state") in states
                ):
                    return path, data
    return None


def _blocked(target: session_review_storage.PendingTarget) -> bool:
    key = target.get("failure_key")
    if not isinstance(key, str) or not key:
        return False
    version = run_skill_batch_evidence.plugin_version(PLUGIN_ROOT)
    failed_version = session_review.failure_version(target, version)
    return _failure_blocks(key, same_version=failed_version == version)


def _failure_blocks(key: str, *, same_version: bool) -> bool:
    if _failure_entry(key, _ACTIVE_FAILURE_STATES) is not None:
        return True
    if _failure_entry(key, frozenset({WI_STATE_ADOPTED, WI_STATE_REJECTED})) is not None:
        session_review.failure_reported(key, reported=False)
        return False
    return same_version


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
    version = run_skill_batch_evidence.plugin_version(PLUGIN_ROOT)
    return not _failure_blocks(key, same_version=record.get("failure_version") == version)


def _targets(*, manual: bool, attempted: set[str]) -> list[session_review_storage.PendingTarget]:
    selected: list[session_review_storage.PendingTarget] = []
    for target in session_review.pending():
        # 同じ呼び出しで準備に失敗した対象は、manualでも再選定せず同じ失敗の反復を避ける。
        if target["key"] in attempted:
            continue
        if session_activity.review_activity({target["session_id"]}).has_activity:
            continue
        if run_skill_batch_records.lacks_record(target):
            if session_review.discard_pending(target):
                print(f"記録ファイルの無い対象を振り返りの待ちから外した: {target['session_id']}", file=sys.stderr)
            continue
        blocked = _blocked(target)
        if not manual and (blocked or target.get("failure_unreported")):
            continue
        if run_skill_batch_records.waiting_for_rollout(target):
            continue
        selected.append(target.copy())
    return selected if any(not target.get("review_batch") for target in selected) else []


class _ReportTarget(TypedDict):
    target_repo: NotRequired[str | None]
    cwd: NotRequired[str | None]


def _report_target(targets: Sequence[_ReportTarget]) -> tuple[str, pathlib.Path]:
    counts = collections.Counter(name for target in targets if (name := target.get("target_repo")))
    chosen = min(counts, key=lambda item: (-counts[item], item)) if counts else _plugin_repository()
    cwd = next(
        (
            pathlib.Path(directory)
            for target in targets
            if target.get("target_repo") == chosen and (directory := target.get("cwd")) and pathlib.Path(directory).is_dir()
        ),
        PLUGIN_ROOT,
    )
    return chosen, cwd


def _batch_work_dir(preferred: pathlib.Path, notes: pathlib.Path) -> pathlib.Path:
    """報告先とは別に、Codexの通常のGit検査を通れる既存作業ツリーを選ぶ。  pyfltr: allow-comment"""
    for path in dict.fromkeys((preferred, PLUGIN_ROOT, notes)):
        if path.is_dir() and git_command.optional_output(["rev-parse", "--is-inside-work-tree"], path, timeout=5) == "true":
            return path.resolve()
    raise ValueError("振り返りの実行cwdに使えるGit作業ツリーが無い。対象かprivate-notesの作業ツリーを確認する")


def _meta_report_target(*, now: datetime.datetime) -> str:
    first = (now - datetime.timedelta(days=7)).strftime("%Y%m%d-%H%M%S")
    last = now.strftime("%Y%m%d-%H%M%S")
    batch_scopes = skill_modes.accepted_scopes("review-session", "batch")
    targets: list[_ReportTarget] = []
    for path in layout.iter_entry_paths(private_notes.default_private_notes()):
        if DATED_NAME.fullmatch(path.name) is None or not first <= path.name[:15] <= last:
            continue
        parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        if parsed is None:
            continue
        data, body = parsed
        kind = data.get("type")
        scope = data.get("scope")
        if (
            (
                (kind == WI_TYPE_AWI and data.get("source") in (None, "add-awi-by-user", _FAILURE_SOURCE))
                or (kind == WI_TYPE_UWI and (data.get("run_skill_report") != "true" or scope in batch_scopes))
                or (kind == WI_TYPE_UWI and uwi_thread.is_thread(body) and uwi_scan.has_user_post(body))
                or (
                    not uwi_thread.is_thread(body)
                    and any(
                        name in {"ユーザーコメント", "回答", QUOTATION_HEADING} and nonempty
                        for name, nonempty in markdown_headings.h2_sections(body)
                    )
                )
            )
            and isinstance(target := data.get("target_repo"), str)
            and target
        ):
            targets.append({"target_repo": target})
    return _report_target(targets)[0]


class _Prepared(TypedDict):
    work_dir: str
    scope_path: str
    unconfirmed_scope: NotRequired[list[dict[str, Any]]]
    recovered_record_lines: NotRequired[list[dict[str, Any]]]
    partial_analysis: NotRequired[bool]
    host: NotRequired[str]
    session_id: NotRequired[str]
    generation: NotRequired[str]
    lane_parent_session_id: NotRequired[str]
    lane_parent_engine: NotRequired[str]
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
    arguments.append("--allow-partial-records")
    output = io.StringIO()
    diagnostics = io.StringIO()
    # prepareは成功JSONをstdout、不足項目などの失敗診断をstderrへ出す。分けて捕捉しないと失敗理由が空になる。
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
    if parent := target.get("lane_parent_session_id"):
        prepared.update(lane_parent_session_id=parent, lane_parent_engine=target["host"])
    return prepared


def _plugin_repository() -> str:
    return plugin_manifest.required_text(PLUGIN_ROOT, "repository")


class _FailureDiagnostics(TypedDict, total=False):
    report_sync: dict[str, Any]
    interruptions: list[run_skill_batch_evidence.Interruption]


def _failure(
    manifest: Mapping[str, Any],
    path: pathlib.Path,
    reason: str,
    *,
    exit_code: int | None = None,
    diagnostics: _FailureDiagnostics | None = None,
) -> None:
    signature: list[Any] = [reason.split(":", 1)[0]]
    if signature[0].startswith("run-skill-exit-"):
        signature.append(sorted(item["key"] for item in manifest["targets"]))
    else:
        normalized = re.sub(r"[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", "<run-id>", reason)
        normalized = re.sub(r"\d{4}-\d\d-\d\dT[0-9:.+-]+Z?", "<timestamp>", normalized)
        signature.append(normalized)
    failure_key = hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode()).hexdigest()
    writer = session_review.BatchWriter(path)
    version = run_skill_batch_evidence.plugin_version(PLUGIN_ROOT)
    failed_batch = writer.fail(
        failure_key,
        reason,
        version=version,
        source=dict(run_skill_batch_evidence.plugin_source(PLUGIN_ROOT, version)),
        exit_code=exit_code,
        diagnostics=dict(diagnostics) if diagnostics is not None else None,
    )
    sync_diagnostic = (failed_batch.get("failure_diagnostics") or {}).get("report_sync", {})
    defer_push = sync_diagnostic.get("reason") in {
        "報告の回復を保留",
        "報告の回復に失敗",
        "報告用UWIのcommitがリモートへ未到達",
    }
    saved = _save_failure_report(
        failure_key,
        lambda: run_skill_batch_evidence.failure_message(failure_key, reason, dict(failed_batch), _plugin_repository()),
        defer_push=defer_push,
    )
    writer.report_failure(synced=saved)


def _save_failure_report(failure_key: str, message: Callable[[], str], *, defer_push: bool = False) -> bool:
    existing = _failure_entry(failure_key, _ACTIVE_FAILURE_STATES)
    saved = False
    if existing is not None:
        report_path, _data = existing
        try:
            # 同じ原因の是正AWIが未完了なら重複投入せず、保存済みの報告の同期だけを確かめる。
            notes = private_notes.default_private_notes()
            with sync.repo_lock(notes, timeout=30):
                relative = report_path.relative_to(notes).as_posix()
                if defer_push:
                    return git_command.optional_stdout(["show", f"@{{u}}:{relative}"], notes) is not None
                sync.commit_and_push(notes, "chore: 振り返りの失敗報告を同期", [relative])
            saved = True
        except OSError, ValueError, RuntimeError, subprocess.SubprocessError:
            _LOG.exception("既存の失敗報告を同期できない。Git同期の診断を直してから次回の起動で再同期する: %s", report_path)
    elif session_review.failure_reported(failure_key):
        saved = True
    else:
        try:
            add.add_entries(
                private_notes.default_private_notes(),
                messages=[message()],
                target_repo=_plugin_repository(),
                source=_FAILURE_SOURCE,
                now=datetime.datetime.now(datetime.UTC),
                storage=sync.Storage(local_only=defer_push),
            )
            saved = not defer_push
        except OSError, ValueError, subprocess.SubprocessError:
            _LOG.exception("振り返りの失敗報告を保存できない。WI保存先を直してから次回の起動で再試行する: %s", failure_key)
            saved = False
    if saved:
        session_review.failure_reported(failure_key, reported=True)
    return saved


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


def _run_weekly(work: str, args: argparse.Namespace, execute: Callable[[argparse.Namespace], int], *, manual: bool) -> int:
    if not manual and (
        not weekly_auto_start_due(work, now=time.time())
        or not weekly_account.confirm_current_account()
        or not weekly_auto_start_due(work, now=time.time())
    ):
        session_review.launch_result()
        return 0
    previous = weekly_schedule.read_record(work)
    start = weekly_schedule.record_path(work)
    definition = weekly_work.DEFINITIONS[work]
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
            return run_skill_weekly_result.resume(definition, args, execute, _weekly_failed)
        slot = getattr(args.resume_record, "weekly_slot", None) or previous.get("slot")
        if isinstance(slot, str):
            args.weekly_slot = slot
        return execute(args)
    work_dir = getattr(args, "work_dir", None)
    if manual:
        latest = weekly_schedule.manual_slot(datetime.datetime.fromtimestamp(time.time(), datetime.UTC))
        if completed := weekly_schedule.completed_slot(work, latest):
            if work == "research":
                research_sources.commit_positions(completed)
            session_review.launch_result()
            outcome.report_success(
                f"{definition.title}の最新の週枠（{completed}）は"
                "結果のUWIが保存済みのため実行しなかった。次の週枠が始まってから実行してください"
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
            source = repo.resolve_repo_id_or_raise(research_repo or _plugin_repository())
            registered = config_settings.repository_settings(check_paths=False).get(source)
            if registered is None or not (work_dir := pathlib.Path(registered["path"])).is_dir():
                if definition.failure_policy == "sync-before-start":
                    raise ValueError(
                        Check.MISTAKE.explain(f"{definition.title}のGit作業ツリーを `atk config repos` で登録する: {source}")
                    )
                work_dir = PLUGIN_ROOT
        stage = "queue"
        args.target_repo = report_target = (
            _meta_report_target(now=now) if research_repo is None else repo.resolve_repo_id_or_raise(research_repo)
        )
        args.work_dir = str(work_dir)
        stage = "execution"
        code = execute(args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        _LOG.error("%sを完了できなかった: %s", definition.title, redact_secrets(str(error)))
        detail = str(error)
        code = 1
    failure_stage, _, failure_detail = (getattr(args, "batch_failure", None) or "").partition(":")
    stage = failure_stage or f"{stage}-{code}"
    if not code and definition.require_saved_result and not run_skill_weekly_result.result_saved(definition, identifier, args):
        stage, code = "result-uwi", 1
    if not code:
        if work == "research":
            research_sources.commit_positions(identifier)
        weekly_schedule.write_record(
            work, {"slot": identifier, "started_at": record["started_at"], "completed_slot": identifier}
        )
        if definition.require_saved_result:
            run_skill_weekly_result.finish(args, identifier)
        return code
    if definition.failure_policy == "count-failures":
        _weekly_failed(definition, record, stage, code)
        return code
    failure_key = hashlib.sha256(f"meta:{stage}".encode()).hexdigest()
    evidence = run_skill_batch_evidence.meta_failure_evidence(
        PLUGIN_ROOT,
        stage=stage,
        detail=detail or failure_detail.strip(),
        log_path=getattr(args, "log_path", None),
        report_target=report_target,
    )
    record.update(
        failure_version=evidence["failure_version"],
        failure_source=evidence["failure_source"],
        failure_diagnostics=evidence["failure_diagnostics"],
        failure_key=failure_key,
        failure_stage=stage,
        exit_code=code,
        report_synced=False,
    )
    weekly_schedule.write_record(work, dict(record))
    _save_meta_failure(start, dict(record))
    return code


def _weekly_failed(definition: weekly_work.WeeklyWork, record: _WeeklyRun | dict[str, Any], stage: str, code: int) -> None:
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
                    f"{datetime.date.today().strftime('%Y-%m-%d')}の週次の予定で`atk run-skill`が起動した{definition.title}"
                    f"（{_plugin_repository().rsplit('/', 1)[-1]}）が失敗し、この回は完了していません。"
                    "以後は1日1回だけ同じ回を再実行します。手動での確認は任意です。"
                    "この対応に問題があれば、「問題がある」を選んで是正内容を書いてください。\n\n"
                    f"最後の失敗は段階 `{stage}`、終了コードは{code}です。同じ回の失敗は1回だけ報告します。"
                    "起票元のagent-toolkitの状態ディレクトリにあるrun-skillのログで原因を確認できます。"
                    f"手動での確認には `atk run-skill --args {definition.mode} review-session` を使えます。\n"
                ],
                target_repo=_plugin_repository(),
                source="run-skill",
                scope=definition.scope,
                entry_type=WI_TYPE_UWI,
                question_type="post-approval",
                now=datetime.datetime.now(datetime.UTC),
            )
            record["failure_reported"] = True
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            _LOG.error("%sの失敗を報告できない。次の失敗で再試行する: %s", definition.title, redact_secrets(str(error)))
    weekly_schedule.write_record(definition.mode, dict(record))


def _save_meta_failure(start: pathlib.Path, record: dict[str, Any]) -> bool:
    saved = _save_failure_report(record["failure_key"], lambda: run_skill_batch_evidence.meta_failure_message(record))
    if saved:
        session_review.write(start, {**record, "report_synced": True})
    return saved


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
    """起動した実プロセスを、親の中断後も排他の検収で使えるよう保存する。"""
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
        # 旧prepareの親は元記録のstemから決まり、待ちのセッションIDと異なる場合がある。  # pyfltr: allow-comment
        legacy = path.parent.parent == managed_temp.temp_root_path() and path.name.startswith("session-review-")
        if not dedicated and not legacy:
            continue
        try:
            scope = managed_temp.contained_target(path / "bundle/scope.json")
            if not scope.is_file():
                raise ValueError(f"準備資料が見つからない: {path}。元の記録を確かめ、新しいbatchとして準備し直してください")
            # 旧領域はwork-dirの親が掃引単位なので、実行者の表示もその直下に置く。  # pyfltr: allow-comment
            directory = path
            if executor is not None:
                directory = managed_temp.create_session_temp("review-batch-owner", path.parent) if legacy else scope.parent
            owner = managed_temp.contained_target(directory / managed_temp.OWNER_FILE)
            owner.write_text(token, encoding="ascii")
        except managed_temp.ManagedTempError as error:
            raise ValueError(str(error)) from error


def dispatch(args: argparse.Namespace, execute: Callable[[argparse.Namespace], int]) -> int:
    """全repo共通排他の下で、既存run-skillによる各回の実行と結果確定を行う。"""
    if args.timeout <= 0 and getattr(args, "resume_record", None) is None:
        outcome.report_failure(
            "--timeoutは正の秒数で指定する", next_action="--timeoutを省略するか正の秒数で再実行する", check=Check.MISTAKE
        )
        return 2

    manual = not os.environ.get(session_review.LAUNCH_ENV) and not getattr(args, "scheduled", False)
    weekly = weekly_schedule.work_of_scope(skill_modes.invocation_scope(args.skill, args.args))
    # 週次の作業の可否は_run_weeklyが作業ごとの共通の判定で決める。  # pyfltr: allow-comment
    if not manual and weekly is None and config.resolve_mutable_setting("session_review_auto_start") == "false":
        session_review.launch_result()
        return 0
    root = session_review.directory()
    root.mkdir(parents=True, exist_ok=True)
    try:
        with filelock.FileLock(str(root / "batch.lock"), timeout=0):
            if weekly is not None:
                return _run_weekly(weekly, args, execute, manual=manual)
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
    """保存済み範囲の分析と報告のローカルcommitを確認して、同じbatchだけを確定する。  pyfltr: allow-comment"""
    diagnostics: _FailureDiagnostics | None = None
    try:
        notes = session_review.resolve_report_notes(manifest.get("report_notes"))
        gap = add.check_run_report_sync(
            notes, run_id=manifest["run_id"], scope=session_review.BATCH_SCOPE, sync_report=True, local_only=True
        )
        session_review.BatchWriter(path).record_report_step(
            "batch-finish",
            {"notes": str(notes), "status": "report-committed" if gap is None else gap.reason},
        )
        if gap is not None:
            # ファイル名やOIDを失敗キーに含めると同じ原因のAWIが重複する。  # pyfltr: allow-comment
            diagnostics = {"report_sync": {"reason": gap.reason, **gap.detail}}
            raise ValueError(f"report-unsynced: 報告の同期を確認できない（{gap.reason}）")
        return run_skill_batch_finalize.complete_batch(manifest, path)
    except filelock.Timeout as error:
        return run_skill_batch_finalize.finish_deferred(manifest, path, error)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        reason = f"finish: {error}"
        _failure(manifest, path, reason, diagnostics=diagnostics)
        outcome.report_failure(
            f"{reason}（実行記録: {path}）",
            next_action=f"分析完了と報告用UWIの同期を確認し、必要なら atk run-skill --resume {manifest['run_id']} で再開する",
        )
        return 1


def _resume_batch(args: argparse.Namespace, execute: Callable[[argparse.Namespace], int]) -> int:
    path = session_review.directory() / "runs" / f"{args.run_id}.json"
    manifest = session_review.BatchWriter(path).load().model_dump(mode="json", exclude_unset=True)
    if str(path) != args.batch_manifest or manifest.get("run_id") != args.run_id:
        outcome.report_failure(
            "再開するbatchの実行識別子と保存先が一致しない", next_action="元のbatch実行記録を確認する", check=Check.MISTAKE
        )
        return 2
    session_review.launch_result(manifest=path)
    if manifest["status"] in {"completed", "resolved"}:
        run_skill_state.mark_completed(args.run_id)
        outcome.report_success(f"既に完了したbatch: {path}")
        return 0
    if execution_live(manifest):
        outcome.report_warning("振り返りの子が実行中", next_action="終了後に同じ実行を再開する")
        return 1
    try:
        if (finished := run_skill_batch_finalize.resume_finished_analysis(manifest, path)) is not None:
            return finished
        if any(prepared.get("work_dir") for prepared in manifest["prepared"]):
            # 掃引の使用中判定から削除までの間に、期限超過の準備資料を再び使い始めない。  # pyfltr: allow-comment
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
            _failure(
                manifest,
                path,
                getattr(args, "batch_failure", None) or f"run-skill-exit-{code}: 元のbatchの再開が完了しなかった",
                exit_code=code,
            )
            return code
        return _finish_batch(manifest, path)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        _failure(manifest, path, f"prepare-or-state: {error}")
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
            # 端末の停止などで実行プロセスだけが終了した回は、原因を示す診断を持たない。
            # 1回目は報告と抑止にせず対象を待ちに残し、同じ対象が続けて中断した場合に失敗として報告する。
            session_review.BatchWriter(path).retry_interrupted(_INTERRUPTED_REASON)
            print(f"実行プロセスが終了した振り返りを再試行の対象へ戻した: {path}", file=sys.stderr)
        elif old["status"] == "running" or any(
            item.get("failure_unreported") and item.get("failure_key") == old.get("failure_key")
            for item in session_review.pending()
        ):
            diagnostics: _FailureDiagnostics | None = (
                {"interruptions": [run_skill_batch_evidence.interruption(item) for item in [*earlier, old]]}
                if interrupted
                else None
            )
            _failure(old, path, old.get("error", _INTERRUPTED_REASON), diagnostics=diagnostics)
            session_review.launch_result(manifest=path)
            return 1
    attempted: set[str] = set()
    prepare_failed = False
    while targets := _targets(manual=manual, attempted=attempted):
        # hookから排他取得までの競合と、同じ呼び出し内での連続自動起動も防ぐ。
        if not manual and not session_review.auto_start_due(now=time.time()):
            break
        attempted.update(target["key"] for target in targets)
        target_repo, cwd = _report_target(targets)
        run_id = uuid.uuid4().hex
        path = runs / f"{run_id}.json"
        launcher = session_registry.ProcessIdentity.of(os.getpid())
        initial: session_review_storage.BatchInput = {
            "run_id": run_id,
            "report_scope": session_review.BATCH_SCOPE,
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
                # 未確定の資料を回収してから、従来どおり対象ごとの管理表保存と縮退判定で準備し直す。 pyfltr: allow-comment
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
            if failed:
                prepare_failed = True
                _prepare_failure(runs, target_repo, failed)
            if failed or deferred:
                omitted = deferred | {target["key"] for target, _ in failed}
                manifest = writer.select([target for target in targets if target["key"] not in omitted], target_repo)
                if not any(not target.get("review_batch") for target in manifest["targets"]):
                    writer.resolve()
                    for _, prepared in prepared_items:
                        with contextlib.suppress(managed_temp.ManagedTempError, OSError):
                            managed_temp.cleanup_managed_temp(prepared["work_dir"])
                    continue

                target_repo, cwd = _report_target(manifest["targets"])
                manifest = writer.select(manifest["targets"], target_repo)
            run_args = argparse.Namespace(**vars(args))
            run_args.target_repo = target_repo
            run_args.work_dir = str(_batch_work_dir(cwd, pathlib.Path(manifest["report_notes"])))
            run_args.batch_manifest, run_args.run_id = str(path), run_id
            code = execute(run_args)
            if getattr(run_args, "batch_launch_deferred", False):
                return code
            manifest = session_review.read(path)
            if code:
                if _pause_for_usage_limit(run_args, path, code):
                    return code
                _failure(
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
            _failure(manifest, path, f"prepare-or-state: {error}")
            return 1
    session_review.launch_result()
    return 1 if prepare_failed else 0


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
            # 1対象の準備失敗で残りの対象と、回答済みの過去UWIを取り込むモデル起動を止めない。
            failed.append((target, str(error)))
            continue
        if prepared is None:
            # 選定後の活動再開は正常な延期であり、失敗抑止せず次の機会へ残す。
            deferred.add(target["key"])
            continue
        prepared_items.append((target["key"], prepared))
    return prepared_items, failed, deferred


def _prepare_failure(
    runs: pathlib.Path, target_repo: str, failed: list[tuple[session_review_storage.PendingTarget, str]]
) -> None:
    """準備に失敗した対象群だけを独立した失敗記録へ移し、既存の失敗報告と抑止へ渡す。"""
    run_id = uuid.uuid4().hex
    path = runs / f"{run_id}.json"
    initial: session_review_storage.BatchInput = {
        "run_id": run_id,
        "manifest_path": str(path),
        "status": "running",
        "started_at": session_review.timestamp(),
        "targets": [target for target, _ in failed],
        "target_repo": target_repo,
        "prepared": [],
    }
    manifest = dict(initial)
    session_review.BatchWriter(path).create(initial)
    _failure(manifest, path, "prepare-or-state: " + "; ".join(reason for _, reason in failed))
